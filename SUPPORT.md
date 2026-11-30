# Getting help with ParlorWave Radio

ParlorWave Radio is an Alpha (`0.1.0-alpha.6`). Bug reports are wanted, and these
three steps answer most questions before anyone has to ask.

## 1. Look at Settings first

Open **ParlorWave Radio → Settings**. The Ready strip at the top names what is
not working (a speaker that has gone, a voice that could not speak, a writing
model that is not answering) and points to where it is fixed.

## 2. Copy ParlorWave's part of Home Assistant's diagnostics

**Settings → Devices & services → ParlorWave Radio → ⋮ → Download diagnostics.**

Open the downloaded file in a text editor and copy **only the `"data"`
section**: the part that starts with `"data": {`, near the end of the file.
That section is ParlorWave's own. It holds only versions, counts, yes/no
states and the codes of the setup steps and problems Settings shows. It holds
no addresses, tokens, entity or speaker names, music titles, calendar or news
text, or anything you typed. Read it before you post it.

**Do not post or attach the whole file.** Home Assistant wraps ParlorWave's
section in details of your own system: your time zone, the folder Home
Assistant runs from (on some installs it contains your user name) and the
other custom integrations you have installed. A bug report does not need them.

## 3. Read the add-on's log

**Settings → Apps → ParlorWave Radio → Log.** Copy the lines from around the
time of the problem. Before you post them, remove anything you would not want
public, such as addresses or the names of your speakers.

## Reporting a bug

Open an issue in this repository using the **Bug report** form. It asks for
your versions and how Home Assistant is installed. Paste the `"data"` section
from step 2, and add the log lines from step 3 if you have them.

## The DJ diagnostics ZIP is not for public issues

ParlorWave's own **Diagnostics Export** (ParlorWave Radio → Settings → Support
details → Broadcast diagnostics → Download diagnostics) downloads a file named
`parlorwave-diagnostics-….zip`. It is a detailed record of the DJ's breaks for
a maintainer to study. It contains what the DJ wrote and said, and the song
and artist names from your library.

**Mask personal information** is ticked by default, but masking is best effort.
Song and artist names stay in the file.

- **Never attach this ZIP to a public issue.**
- If a maintainer asks for it, they will tell you how to send it privately.

## Security problems

If you think you have found a security problem, do not describe it in a public
issue. Open an issue that says only that you have a security report, and a
maintainer will arrange a private way to send the details.
