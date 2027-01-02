/* UMM Player for Mac.app: plays recordings, and is what opens .ummv files.  A
   window with the player's page in it (media/camera/open_recordings.html, which
   does the unlocking and the playing), and what a page cannot do by itself: be
   given files, and put saved ones on the disk.  It needs neither Python nor the
   rest of UMM, so a copy of the app works on any Mac.  build_macos_app.sh
   builds it.

   The page can read only the files that were opened with the app: each has an
   address of its own, umm-player://app/file/N.  It can write only where a save
   panel has said. */
#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>

static NSString *const SCHEME = @"umm-player";
static const NSUInteger MOST = 5000;                 /* recordings from one folder */

@interface Player : NSObject <NSApplicationDelegate, WKURLSchemeHandler, WKScriptMessageHandler, WKNavigationDelegate, WKUIDelegate>
@property NSWindow *window;
@property WKWebView *web;
@property NSMutableArray<NSURL *> *files;            /* those it may read, by number */
@property NSMutableArray<NSURL *> *early;            /* opened before the page was there */
@property NSMutableDictionary<NSNumber *, NSURL *> *targets;  /* those it may write */
@property NSInteger lastTarget;
@property BOOL ready;
@end

@implementation Player

static BOOL recording(NSURL *u) {
    NSString *e = u.pathExtension.lowercaseString;
    return ([e isEqual:@"ummv"] || [e isEqual:@"mp4"]) && ![u.lastPathComponent hasPrefix:@"."];
}

- (NSArray *)described:(NSArray<NSURL *> *)urls {    /* as the page wants them, and numbered */
    NSMutableArray *out = [NSMutableArray array];
    for (NSURL *u in urls) {
        NSDate *t = nil; [u getResourceValue:&t forKey:NSURLContentModificationDateKey error:nil];
        NSUInteger n = [self.files indexOfObject:u];
        if (n == NSNotFound) { n = self.files.count; [self.files addObject:u]; }
        [out addObject:@{@"name": u.lastPathComponent, @"folder": u.URLByDeletingLastPathComponent.path ?: @"", @"path": u.path ?: @"",
                         @"time": @(floor(t.timeIntervalSince1970 * 1000)), @"url": [NSString stringWithFormat:@"/file/%lu", (unsigned long)n]}];
    }
    return out;
}

- (NSArray<NSURL *> *)found:(NSArray<NSURL *> *)urls folder:(BOOL *)folder {   /* folders: the recordings in them */
    NSMutableArray *out = [NSMutableArray array];
    for (NSURL *u in urls) {
        NSNumber *dir = nil; [u getResourceValue:&dir forKey:NSURLIsDirectoryKey error:nil];
        if (!dir.boolValue) { if (recording(u)) [out addObject:u.URLByStandardizingPath]; continue; }
        *folder = YES;
        NSDirectoryEnumerator *all = [NSFileManager.defaultManager enumeratorAtURL:u includingPropertiesForKeys:@[NSURLContentModificationDateKey]
            options:NSDirectoryEnumerationSkipsHiddenFiles | NSDirectoryEnumerationSkipsPackageDescendants errorHandler:^BOOL(NSURL *x, NSError *e) { return YES; }];
        for (NSURL *f in all) {
            if (all.level > 4) { [all skipDescendants]; continue; }
            if (recording(f)) [out addObject:f.URLByStandardizingPath];
            if (out.count >= MOST) break;
        }
    }
    return out;
}

static NSString *json(id x) {
    NSData *d = [NSJSONSerialization dataWithJSONObject:@[x] options:0 error:nil];
    return d ? [[NSString alloc] initWithData:d encoding:NSUTF8StringEncoding] : @"[null]";
}

- (void)give:(NSArray<NSURL *> *)urls {              /* opened from the Finder, or the menu */
    if (!self.ready) { [self.early addObjectsFromArray:urls]; return; }
    BOOL folder = NO; NSArray *f = [self described:[self found:urls folder:&folder]];
    [self.web evaluateJavaScript:[NSString stringWithFormat:@"ummOpen(%@[0],%@);0", json(f), folder ? @"true" : @"false"] completionHandler:nil];
    [self.window makeKeyAndOrderFront:nil];
}

/* ── what the page asks for ─────────────────────────────────────────────── */

- (void)reply:(id)to with:(id)value {
    [self.web evaluateJavaScript:[NSString stringWithFormat:@"ummReply(%@[0],%@[0]);0", json(to), json(value)] completionHandler:nil];
}

- (void)userContentController:(WKUserContentController *)c didReceiveScriptMessage:(WKScriptMessage *)m {
    if (!m.frameInfo.isMainFrame || ![m.body isKindOfClass:NSDictionary.class]) return;
    NSDictionary *d = m.body; id to = d[@"id"]; NSString *what = d[@"what"];
    if (![to isKindOfClass:NSNumber.class]) return;
    if ([what isEqual:@"ready"]) {
        self.ready = YES; BOOL folder = NO; NSArray *f = [self described:[self found:self.early folder:&folder]]; [self.early removeAllObjects];
        [self reply:to with:@{@"files": f, @"folder": @(folder)}];
    } else if ([what isEqual:@"pick"]) [self pick:[d[@"folder"] boolValue] then:^(NSArray *urls, BOOL folder) {
        [self reply:to with:urls ? @{@"files": [self described:urls]} : @{}]; }];
    else if ([what isEqual:@"where"] && [d[@"names"] isKindOfClass:NSArray.class]) [self where:d[@"names"] for:to];
    else if ([what isEqual:@"write"]) [self reply:to with:[self write:d]];
    else [self reply:to with:@{@"why": @"This version cannot do that."}];
}

- (void)pick:(BOOL)folder then:(void (^)(NSArray *, BOOL))then {
    NSOpenPanel *p = [NSOpenPanel openPanel];
    p.canChooseDirectories = folder; p.canChooseFiles = !folder; p.allowsMultipleSelection = YES;
    p.message = folder ? @"Choose a folder of recordings. UMM keeps them in umm/Recordings, in your home folder." : @"Choose one recording, or several.";
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
    if (!folder) p.allowedFileTypes = @[@"ummv", @"mp4"];
#pragma clang diagnostic pop
    NSURL *home = [[NSURL fileURLWithPath:NSHomeDirectory()] URLByAppendingPathComponent:@"umm/Recordings"];
    if ([home checkResourceIsReachableAndReturnError:nil] && !self.files.count) p.directoryURL = home;
    [p beginSheetModalForWindow:self.window completionHandler:^(NSModalResponse r) {
        if (r != NSModalResponseOK) return then(nil, folder);
        BOOL f = NO; then([self found:p.URLs folder:&f], folder);
    }];
}

static NSString *plainName(id n) {                   /* a name, and nothing that is a path */
    NSString *s = [n isKindOfClass:NSString.class] ? [[n lastPathComponent] stringByReplacingOccurrencesOfString:@":" withString:@"-"] : @"";
    return s.length && ![s hasPrefix:@"."] && ![s isEqual:@"/"] ? s : @"recording.mp4";
}

- (void)where:(NSArray *)names for:(id)to {          /* one: its name and place; several: a folder */
    void (^answer)(NSArray<NSURL *> *) = ^(NSArray<NSURL *> *urls) {
        NSMutableArray *n = [NSMutableArray array];
        for (NSURL *u in urls) { self.targets[@(++self.lastTarget)] = u; [n addObject:@(self.lastTarget)]; }
        [self reply:to with:@{@"to": n}];
    };
    void (^into)(NSURL *) = ^(NSURL *folder) {
        NSMutableArray *urls = [NSMutableArray array]; NSMutableSet *taken = [NSMutableSet set];
        for (id n in names) {                        /* never over one that is there */
            NSString *name = plainName(n), *stem = name.stringByDeletingPathExtension; NSURL *u = [folder URLByAppendingPathComponent:name];
            for (int i = 2; [taken containsObject:u.path] || [NSFileManager.defaultManager fileExistsAtPath:u.path]; i++)
                u = [folder URLByAppendingPathComponent:[NSString stringWithFormat:@"%@ %d.%@", stem, i, name.pathExtension]];
            [taken addObject:u.path]; [urls addObject:u];
        }
        answer(urls);
    };
#ifdef UMM_TEST
    into([NSURL fileURLWithPath:@(getenv("UMM_PLAYER_SAVE"))]); return;
#endif
    if (names.count == 1) {
        NSSavePanel *p = [NSSavePanel savePanel]; p.nameFieldStringValue = plainName(names[0]);
        p.message = @"The saved video is not encrypted: anyone who has it can play it.";
        [p beginSheetModalForWindow:self.window completionHandler:^(NSModalResponse r) { if (r == NSModalResponseOK && p.URL) answer(@[p.URL]); else [self reply:to with:@{}]; }];
        return;
    }
    NSOpenPanel *p = [NSOpenPanel openPanel]; p.canChooseDirectories = p.canCreateDirectories = YES; p.canChooseFiles = NO; p.prompt = @"Save here";
    p.message = [NSString stringWithFormat:@"Choose a folder for the %lu videos. They are not encrypted: anyone who has them can play them.", (unsigned long)names.count];
    [p beginSheetModalForWindow:self.window completionHandler:^(NSModalResponse r) {
        if (r == NSModalResponseOK && p.URL) into(p.URL); else [self reply:to with:@{}];
    }];
}

- (NSDictionary *)write:(NSDictionary *)d {
    id n = d[@"to"]; NSURL *u = [n isKindOfClass:NSNumber.class] ? self.targets[n] : nil;
    NSData *b = [d[@"data"] isKindOfClass:NSString.class] ? [[NSData alloc] initWithBase64EncodedString:d[@"data"] options:0] : nil;
    if (!u || !b) return @{@"why": @"It could not be saved."};
    NSURL *part = [u URLByAppendingPathExtension:@"part"]; NSError *e = nil; BOOL ok;    /* whole, or not there */
    if ([d[@"first"] boolValue]) ok = [b writeToURL:part options:0 error:&e];
    else {
        NSFileHandle *h = [NSFileHandle fileHandleForWritingToURL:part error:&e]; ok = h != nil;
        @try { [h seekToEndOfFile]; [h writeData:b]; [h closeFile]; } @catch (NSException *x) { ok = NO; }
    }
    if (ok && [d[@"last"] boolValue]) {
        [NSFileManager.defaultManager removeItemAtURL:u error:nil];          /* the panel asked */
        ok = [NSFileManager.defaultManager moveItemAtURL:part toURL:u error:&e]; [self.targets removeObjectForKey:n];
    }
    if (ok) return @{};
    [NSFileManager.defaultManager removeItemAtURL:part error:nil];
    return @{@"why": e ? [NSString stringWithFormat:@"It could not be saved: %@", e.localizedDescription] : @"It could not be saved: is the disk full?"};
}

/* ── the page's own addresses ───────────────────────────────────────────── */

- (void)webView:(WKWebView *)w startURLSchemeTask:(id<WKURLSchemeTask>)t {
    NSURL *u = t.request.URL; NSData *d = nil; NSString *type = @"application/octet-stream";
    if ([u.path isEqual:@"/"] || !u.path.length) {
        d = [NSData dataWithContentsOfURL:[NSBundle.mainBundle URLForResource:@"player" withExtension:@"html"]]; type = @"text/html; charset=utf-8";
    } else if ([u.path hasPrefix:@"/file/"]) {
        NSInteger n = [u.path substringFromIndex:6].integerValue;
        if (n >= 0 && n < (NSInteger)self.files.count) {
            long long first = [u.query hasPrefix:@"first="] ? [u.query substringFromIndex:6].longLongValue : 0;
            if (first > 0) { NSFileHandle *h = [NSFileHandle fileHandleForReadingFromURL:self.files[n] error:nil]; d = [h readDataOfLength:(NSUInteger)first]; [h closeFile]; }
            else d = [NSData dataWithContentsOfURL:self.files[n] options:NSDataReadingMappedIfSafe error:nil];
        }
    }
    [t didReceiveResponse:[[NSHTTPURLResponse alloc] initWithURL:u statusCode:d ? 200 : 404 HTTPVersion:@"HTTP/1.1"
        headerFields:@{@"Content-Type": type, @"Content-Length": [@(d.length) stringValue], @"Cache-Control": @"no-store"}]];
    if (d.length) [t didReceiveData:d];
    [t didFinish];
}
- (void)webView:(WKWebView *)w stopURLSchemeTask:(id<WKURLSchemeTask>)t {}

- (void)webView:(WKWebView *)w decidePolicyForNavigationAction:(WKNavigationAction *)a decisionHandler:(void (^)(WKNavigationActionPolicy))ok {
    ok([a.request.URL.scheme isEqual:SCHEME] ? WKNavigationActionPolicyAllow : WKNavigationActionPolicyCancel);     /* nowhere else */
}
- (void)webViewWebContentProcessDidTerminate:(WKWebView *)w { self.ready = NO; [w reload]; }

/* ── the app ────────────────────────────────────────────────────────────── */

- (void)application:(NSApplication *)a openFiles:(NSArray<NSString *> *)names {
    NSMutableArray *u = [NSMutableArray array]; for (NSString *n in names) [u addObject:[NSURL fileURLWithPath:n]];
    [self give:u]; [a replyToOpenOrPrint:NSApplicationDelegateReplySuccess];
}
- (void)openOnes:(id)s { [self.window makeKeyAndOrderFront:nil]; [self pick:NO then:^(NSArray *u, BOOL f) { if (u) [self give:u]; }]; }
- (void)openFolder:(id)s {
    [self.window makeKeyAndOrderFront:nil];
    [self pick:YES then:^(NSArray *u, BOOL f) { if (u) [self.web evaluateJavaScript:[NSString stringWithFormat:@"ummOpen(%@[0],true);0", json([self described:u])] completionHandler:nil]; }];
}

static NSMenuItem *row(NSMenu *m, NSString *t, SEL a, NSString *k) { return [m addItemWithTitle:t action:a keyEquivalent:k]; }
static NSMenu *under(NSMenu *bar, NSString *t) { NSMenu *m = [[NSMenu alloc] initWithTitle:t]; [bar addItemWithTitle:t action:nil keyEquivalent:@""].submenu = m; return m; }

- (void)applicationWillFinishLaunching:(NSNotification *)n {
    NSMenu *bar = [NSMenu new], *m = under(bar, @"UMM Player");
    row(m, @"About UMM Player", @selector(orderFrontStandardAboutPanel:), @""); [m addItem:NSMenuItem.separatorItem];
    row(m, @"Hide UMM Player", @selector(hide:), @"h"); row(m, @"Quit UMM Player", @selector(terminate:), @"q");
    m = under(bar, @"File"); row(m, @"Open Recordings\u2026", @selector(openOnes:), @"o").target = self;
    row(m, @"Open a Folder\u2026", @selector(openFolder:), @"O").target = self; [m addItem:NSMenuItem.separatorItem]; row(m, @"Close", @selector(performClose:), @"w");
    m = under(bar, @"Edit"); row(m, @"Cut", @selector(cut:), @"x"); row(m, @"Copy", @selector(copy:), @"c"); row(m, @"Paste", @selector(paste:), @"v"); row(m, @"Select All", @selector(selectAll:), @"a");
    m = under(bar, @"Window"); row(m, @"Minimize", @selector(performMiniaturize:), @"m"); row(m, @"Zoom", @selector(performZoom:), @"");
    row(m, @"Enter Full Screen", @selector(toggleFullScreen:), @"f").keyEquivalentModifierMask = NSEventModifierFlagCommand | NSEventModifierFlagControl;
    NSApp.mainMenu = bar; NSApp.windowsMenu = m;

    WKWebViewConfiguration *c = [WKWebViewConfiguration new];
    c.websiteDataStore = WKWebsiteDataStore.nonPersistentDataStore;          /* it keeps nothing */
    c.mediaTypesRequiringUserActionForPlayback = WKAudiovisualMediaTypeNone;
    [c setURLSchemeHandler:self forURLScheme:SCHEME]; [c.userContentController addScriptMessageHandler:self name:@"umm"];
    [c.userContentController addUserScript:[[WKUserScript alloc] initWithSource:@"window.ummHost={kind:'mac',dialogs:true};" injectionTime:WKUserScriptInjectionTimeAtDocumentStart forMainFrameOnly:YES]];
    @try { [c.preferences setValue:@YES forKey:@"fullScreenEnabled"]; } @catch (NSException *x) {}     /* the video's own button */
    self.web = [[WKWebView alloc] initWithFrame:NSMakeRect(0, 0, 1100, 720) configuration:c];
    self.web.navigationDelegate = self; self.web.UIDelegate = self;
    self.window = [[NSWindow alloc] initWithContentRect:self.web.frame styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable
                                                backing:NSBackingStoreBuffered defer:NO];
    self.window.title = @"UMM Player"; self.window.contentView = self.web; self.window.minSize = NSMakeSize(420, 420); self.window.releasedWhenClosed = NO;
    self.window.collectionBehavior = NSWindowCollectionBehaviorFullScreenPrimary; [self.window center]; [self.window setFrameAutosaveName:@"player"];
    [self.web loadRequest:[NSURLRequest requestWithURL:[NSURL URLWithString:[SCHEME stringByAppendingString:@"://app/"]]]];
}
- (void)applicationDidFinishLaunching:(NSNotification *)n {
#ifndef UMM_TEST
    [self.window makeKeyAndOrderFront:nil]; [self.window makeFirstResponder:self.web]; [NSApp activateIgnoringOtherApps:YES];
#else                                                /* tests/test_player.py's build: out of sight, and runs a script */
    const char *t = getenv("UMM_PLAYER_TEST");
    self.window.alphaValue = 0; [self.window setFrameOrigin:NSMakePoint(-6000, -6000)]; [self.window orderBack:nil];
    NSString *js = [NSString stringWithContentsOfFile:@(t) encoding:NSUTF8StringEncoding error:nil];
    [NSTimer scheduledTimerWithTimeInterval:0.25 repeats:YES block:^(NSTimer *x) {
        [self.web evaluateJavaScript:js completionHandler:^(id r, NSError *e) { if ([r isKindOfClass:NSString.class]) { printf("%s\n", [r UTF8String]); exit(0); } }]; }];
#endif
}
- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)a { return YES; }    /* and with it, what was unlocked */
@end

int main(int argc, const char **argv) {
    @autoreleasepool {
#ifdef UMM_TEST
        NSApplication.sharedApplication.activationPolicy = NSApplicationActivationPolicyAccessory;
#endif
        static Player *p; p = [Player new]; p.files = [NSMutableArray array]; p.early = [NSMutableArray array]; p.targets = [NSMutableDictionary dictionary];
        NSApplication.sharedApplication.delegate = p; [NSApp run];
    }
    return 0;
}
