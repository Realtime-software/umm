Sound files for the speaker agent (umm_speaker, mtype 24)
========================================================

Put sound files here (.wav .mp3 .aiff .aif .m4a .ogg .flac) and play one
by its name:

    Speaker,Play Char[filename] "alarm.wav"
    Speaker,Play Char[filename] "alarm.wav" Int[count] 3

Two come with UMM: alarm.wav, and chime.wav, which is gentler.

A file elsewhere is played by its full path.  Sounds already on the
machine:

    macOS             /System/Library/Sounds/Glass.aiff (and others)
    Raspberry Pi OS   /usr/share/sounds/alsa/Front_Center.wav (and others)
    Windows           C:\Windows\Media\Alarm01.wav (and others; .wav only)

An alarm clock, every day at 07:00: the sound three times, then the words
(they wait for the sound to finish), and more words five minutes later:

    Timer,Request UTime[start] 07:00 Int[days] 1
        Msg{Speaker,Play Char[filename] "alarm.wav" Int[count] 3} UTime 1
        Msg{Speaker,Say Char[text] "Wake up!"} UTime 300
        Msg{Speaker,Say Char[text] "Five minutes gone. Time to get up."}

(all on one line).  See the Developer Guide, Vol 2, the
speaker section.
