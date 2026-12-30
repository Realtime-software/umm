Agent Library entries
=====================

This folder holds agents added from the UMM Agent Library:

    https://umm.braham.net/library/

To add one, download its zip, then either

  - in the UMM Manager: Agents, Add from library..., and choose the zip; or
  - from a terminal:    runumm library add ~/Downloads/numberwords-1.0.zip

runumm checks the zip, unpacks it here (library/NAME/) and adds its sections
to umm.local.conf. Its message names are then shown everywhere, without
--project. Start it from the Agents page, where it is on the Library card
near the bottom, or with runumm start NAME. Nothing needs restarting.

    runumm library list            what is here
    runumm library remove NAME     stops it, takes its sections out of
                                   umm.local.conf and moves its folder to
                                   library/.removed/ (delete that yourself)

Adding a newer version of an entry replaces the old one, which is kept in
library/.removed/.

An entry runs code from its author. Entries are reviewed before the library
publishes them, and runumm refuses an entry that tries to change UMM's own
settings, but read it first if you are unsure.
