# Changelog

## 0.3.93 — 1 January 2027

**Easier to find in the Marketplace.** Home Assistant 2027.1 lets you filter
the Marketplace by how an integration connects. Vome now says that it uses the
cloud, so it shows up under that filter.

Bundles the Vome integration 0.9.77.

## 0.3.92 — 29 December 2026

**The Home Assistant Score shows the new result.** After you ran a check, the
score in Home Assistant could stay at the old number: it took the report from
before as the answer. It now waits for the check you started, also when that
has to queue for a while.

**No more recorder warning about the score.** Home Assistant logged that the
score's attributes were too large to save. The findings are still on the
sensor; only the score itself is kept in the history.

**Large answers come through.** On a big home, some lists (the Marketplace, for
one) were too large for Vome to pass on, and failed without saying why. The
limit is now twice as high, and past it you are told.

Bundles the Vome integration 0.9.76.

## 0.3.91 — 22 December 2026

**Your AI can use the tools your other integrations offer.** Some
integrations come with tools for AI assistants: KNX can read its bus and
project, for example. Until now only Home Assistant's own assistant could use
them. An AI connected through Vome can now list them, and run one if you allow
it.

It is off until you turn it on: on vome.io, under Account → API tokens, edit
the key and tick **Use other integrations' AI tools**. These tools act inside
Home Assistant, past the key's other limits, so tick it only for an AI you
trust with that home. Unless a tool says it is harmless, your AI is told to
ask you first, and vome.io's log shows which tool ran.

Bundles the Vome integration 0.9.75.

## 0.3.90 — 17 December 2026

**Dashboard pictures for your AI, without your login.** An AI working on your
dashboards through Vome can now see how a view looks. Vome takes the picture
as a read-only "Vome viewer" that this version adds to Home Assistant: it can
look but not change anything, each sign-in lasts five minutes, and Vome keeps
neither the sign-in nor the picture. Camera pictures stay blank unless you
ticked Cameras for that key on vome.io. Dashboards marked "Admin only" are
never shot.

**Your home can list what it understands.** Vome can now ask Home Assistant
which commands it accepts, so an AI uses the ones your version really has.

Bundles the Vome integration 0.9.74.

## 0.3.89 — 17 December 2026

**The "Deprecated use of the Supervisor API token" repair.** If you use
ESPHome through Vome, Home Assistant may have shown this repair since
December. One cause was Vome: it looked up your ESPHome app in a way Home
Assistant is retiring, and that would have stopped working in Home Assistant
2027.6. Vome now asks through Home Assistant's own Supervisor connection. The
repair goes after Home Assistant's machine is next restarted. If it comes back,
something else in your setup makes the same kind of call; **Learn more** on the
repair says how to find it.

Bundles the Vome integration 0.9.73.

## 0.3.88 — 11 December 2026

**"AI tools", as Home Assistant calls it now.** Since Home Assistant 2026.11,
the conversation agent setting where you tick Vome is called **AI tools**
(it used to be *Control Home Assistant*). The Vome app and the integration's
Configure page now use the new name, and mention the old one for anyone on an
older Home Assistant.

**In the Marketplace.** The integration now names its categories (cloud and
developer tools, AI models, monitoring), so Home Assistant's Marketplace lists
it alongside the built-in ones, and its Marketplace page leaves out the parts
of our README about how Vome is built.

Bundles the Vome integration 0.9.72.

## 0.3.87 — 7 December 2026

**Finding files in a big folder.** When an AI agent lists a folder through
Vome, it can now filter by name and sort newest first across the whole folder,
then page through the result. Before, a listing stopped at the first 500
files in name order before any filter was applied. In a folder of thousands of
camera snapshots, that meant the day's latest photos never showed up. Each
file in a listing now also shows when it was last changed.

Bundles the Vome integration 0.9.71.

## 0.3.86 — 16 November 2026

**Vome switches work again.** Vome 0.3.84 and 0.3.85 could not fetch your
switches from Vome, so every Vome switch showed as unavailable after the
update and changes to them stopped coming in. This release fixes that; your
switches come back on their own, with their names and automations as they
were. Nothing was lost on Vome's side. Remote access, the health score and
the rest of Vome kept working throughout.

Bundles the Vome integration 0.9.70.

## 0.3.85 — 15 November 2026

**A Vome switch shows its name once.** Every Vome switch showed its name
twice, such as "Lamp Lamp", because the switch and the device it belongs to
were both named after it. It now shows just "Lamp", and renaming the switch on
Vome renames it here too. Entity ids you already have stay as they are, so
your automations keep working; a new switch gets switch.lamp rather than
switch.lamp_lamp. A name you gave the switch yourself in Home Assistant is
kept, and still shows after the device's name.

Bundles the Vome integration 0.9.69.

## 0.3.84 — 15 November 2026

**Change a switch's details from an automation, a script or an agent.** The
new action `vomesync.update_switch` changes the name, description, location,
category, link or pictures of a switch you own, or makes it public or
private. Before, only the integration's options could, so an agent working
on your home through the Vome MCP could make a switch but never change it.

**Making a switch public no longer asks for a CAPTCHA that nothing could
give.** The options refused to make a switch public without a CAPTCHA token,
though Vome doesn't ask for one and nowhere handed one out. Vome now decides:
the token goes if you give one, and you're told one is needed only when Vome
says so. A home whose owner pays for Vome gets a pass from Vome instead, which
the Vome MCP fetches by itself.

**Taking payments for a switch.** `vomesync.connect_payments` takes the
country and email Stripe needs to open your payout account, and
`vomesync.payments_status` says when card payments through Vome are still
invite-only for your account.

Bundles the Vome integration 0.9.68.

## 0.3.83 — 14 November 2026

**Forgetting a switch sticks.** Removing a switch you subscribed to, when it
no longer exists on Vome, took it away until Home Assistant next restarted,
and then it came back and went on asking Vome about it. It is now removed
for good.

Bundles the Vome integration 0.9.67.

## 0.3.82 — 13 November 2026

**Firmware for a Vome-hosted home can build on Vome's build server.** If your
home runs on Vome, Vome can now pair its ESPHome with a build server, so a
firmware build runs there instead of using your home's own memory. The Vome
integration now checks the build server's fingerprint before pairing and
refuses one that doesn't match the server Vome started. With that check, a
build server on a private address is allowed too, which a Vome-hosted home
needs.

Bundles the Vome integration 0.9.66.

## 0.3.81 — 6 November 2026

**Vome CHAP is kept up to date on a standby.** If you use Vome CHAP, this app
now updates it on the install whose Home Assistant is stopped, which nothing
else could do: an app may not update itself, and Home Assistant's automatic
updates need Home Assistant running. It does so only while Home Assistant is
stopped and only if automatic updates are on for Vome CHAP. For this, the
app now asks for the Supervisor's *manager* role; it uses it for nothing
else. If you don't use Vome CHAP, it does nothing.

## 0.3.80 — 5 November 2026

**Vome backups show their progress.** Home Assistant's backup page now fills
its progress bar while a backup goes up to Vome, as it already did for
Dropbox, SFTP and the others. Before, it sat empty until the upload ended.

**Home Assistant 2026.11: tick Vome where you want it.** From 2026.11, Home
Assistant shares an assistant's tools nowhere until an administrator ticks
them. For Assist, that is **Control Home Assistant** on your voice assistant,
as before. For an AI app connected to Home Assistant's own MCP server, tick
**Vome** in the *Model Context Protocol Server* integration's settings too.
The Vome panel's Chat page now says so.

**The chat cannot start Home Assistant's remote Python debugger.**
`debugpy.start` runs arbitrary code, so it joins the actions the chat
always refuses.

Bundles the Vome integration 0.9.65.

## 0.3.79 — 4 November 2026 (main)

Released from main with the Vome AI work of 0.3.76 to 0.3.78 below, on top of
0.3.74; Develop's 0.3.75 and later followed in 0.3.80.

**Vome can look at your camera pictures and hear your voice commands** (early
access). Turn on "AI for cameras and voice" in the Vome integration's
Configure menu and two things appear:

- an AI task, `ai_task.vome_ai`, for automations such as "when the doorbell
  rings, is it a person or a parcel?" It answers in words, or as data when
  the task gives a structure (`animal_seen`, `count`, ...).
- **Vome hearing**, a speech-to-text engine for your voice assistant. The
  names of your rooms and devices go along as hints.

Both are paid from the home's **Brainpower** at Vome, with a few kronor free
each month. A picture costs well under one öre, a command less than one.
Pictures are shrunk to 1024 pixels in your own Home Assistant before they go
anywhere; they go to Anthropic and audio to Deepgram, and Vome keeps no copy.

Vome can also carry a short recording into this Home Assistant's
speech-to-text, so a voice assistant's hearing can be tested from anywhere.
Only speech-to-text accepts audio this way.

## 0.3.78 — 4 November 2026

**A voice assistant's hearing can be tested from anywhere.** Vome can now
carry a short recording into this Home Assistant's speech-to-text, so a
coding agent can check that "Tänd i köket" is heard right without anyone
standing at the microphone. Only speech-to-text accepts audio this way.

## 0.3.77 — 4 November 2026

**Vome AI answers in a structure again on every Home Assistant.** An AI task
with a `structure` (say `animal_seen`, `count`) failed on homes without the
OpenAI or Google integrations installed; it no longer needs anything Home
Assistant doesn't ship.

## 0.3.76 — 4 November 2026

**Vome can look at your camera pictures and hear your voice commands** (early
access). Turn on "AI for cameras and voice" in the Vome integration's
Configure menu and two things appear: an AI task, `ai_task.vome_ai`, for
automations such as "when the doorbell rings, is it a person or a parcel?",
and **Vome hearing**, a speech-to-text engine for your voice assistant. Both
are paid from the home's **Brainpower** at Vome, with a few kronor free each
month. A picture costs well under one öre, a command less than one. Pictures
are shrunk to 1024 pixels in your own Home Assistant before they go anywhere;
they go to Anthropic and audio to Deepgram, and Vome keeps no copy.

## 0.3.75 — 3 November 2026

**Vome is on Home Assistant's Model Context Protocol page.** Home Assistant
2026.10 lists the MCP servers your apps offer under Settings → Devices &
services, next to ESPHome Device Builder. The Vome app now offers one too.
Click Add, and your Assist agents can answer "is my remote access up?",
"what's my health score?" and "is CHAP protecting this home?" by choosing
Vome under their "Control Home Assistant" setting. These tools only look.
They show what anyone who is not an administrator may see, because Home
Assistant does not tell an MCP server who is asking.

**The AI chat knows about Vome.** The chat tools now include Vome's own:
remote access status, the health score and its findings, CHAP, and (for
administrators) the backups this home keeps with Vome. These work in the
Vome panel's Chat page and in Assist through the "Vome" LLM API.

Bundles the Vome integration 0.9.60.

## 0.3.74 — 25 October 2026

**Every YAML change the app makes is in your logbook.** When the Vome app
changes a YAML file for a coding agent, or saves or deletes an automation
for the chat, Home Assistant's logbook now says so. For example: "Vome wrote
configuration.yaml for a Vome remote file request". The app's log has the
same line. Nothing is recorded for a change that was refused.

## 0.3.73 — 25 October 2026

**Vome's actions are for administrators only.** Everything the Vome
integration offers as an action changes the remote link, the relay, your
switches or Home Assistant's own settings, or hands back a key. A household
member's account could call these too. Now Home Assistant refuses anyone who
is not an administrator. Automations, and the Vome app's own panel, work as
before.

**The Vome app now makes the YAML changes.** Home Assistant integrations may
not write your YAML configuration, so the integration no longer does. When a
coding agent changes configuration.yaml or another YAML file over the remote
link, or the chat saves or deletes an automation, the Vome app does it. The
app saves automations through Home Assistant's own automation editor. Without
the app installed, YAML can still be read, and other files changed. The chat
gives you the automation and tells you where to paste it.

**No more nudging HACS.** The integration used to start HACS's update check
for custom repositories after a restart. It no longer reaches into HACS.

**Less work on Home Assistant's main thread.** Getting the end-to-end
certificate, finding a file for a remote request, and the panel's status no
longer touch the disk while Home Assistant waits.

Needs Home Assistant 2025.6 or newer (integration 0.9.58).

## 0.3.72 — 22 October 2026

**A warning before a temporary link ends.** A coding agent key issued
without an account lasts two days, and a login-free health check's link
lasts one. Both said so once, when they started, and then the key simply
stopped working, usually in the middle of an agent session. Settings →
Repairs now says how long is left, twelve hours before a key's trial ends
and four hours before a health check's link does, and how to keep it. The
warning goes away by itself once the link is kept or has ended
(integration 0.9.57).

## 0.3.71 — 21 October 2026

**A firmware build that loses its connection keeps going.** A long
ESPHome build (a full esp-idf rebuild takes several minutes) could drop
the connection to the ESPHome dashboard while the dashboard was busy
compiling, and Vome reported the build as failed although it carried on
and finished. Vome now waits longer for a busy dashboard, and if the
connection still drops it follows the same build again.

**Media folders you named in `media_dirs:` can be read through Vome.** A
coding agent asking for `frontpath/photo.jpg` was looking under /media
only. A folder your configuration names is now found by its name, and it
shows up in the media listing (integration 0.9.56).

**Slow actions get their answer back.** When a caller asks for longer (an
AI task looking at a camera image takes up to twenty seconds), the home
now waits that long for Home Assistant instead of a fixed thirty seconds.

## 0.3.70 — 21 October 2026

**When Vome refuses this home's link, Repairs says why.** A coding agent
key's two-day trial that has ended, a health-score link nobody kept, or a
link removed on vome.io all leave a home whose secret Vome no longer
accepts. 0.3.69 would have reported that, after ten minutes, as remote
access being down and suggested checking the internet connection. It now
raises a separate issue at once, worded for which of the three it is and
how to link again. The Remote access sensor gains a `rejected` attribute,
and the home stops redialling every minute: it retries every fifteen
minutes until the link works again (integration 0.9.55).

## 0.3.69 — 21 October 2026

**A Remote access sensor.** The Vome device in Home Assistant now has a
binary sensor, **Remote access**, that is on while this home's tunnel to
Vome is open and off while it is not, with when it last opened and closed
as attributes. An automation can now tell you when the house drops off
Vome, and a dashboard can show it as a plain dot. It is unavailable, not
off, in a home that has never been linked (integration 0.9.54).

**Settings → Repairs says when remote access has been down too long.**
Short drops (a router reboot, a Vome deploy) are reconnected quietly as
before. If the tunnel stays closed for ten minutes, a Repairs issue tells
you so and what to check; it clears itself when the connection returns.
Unlinking or restarting never raises it.

**Download diagnostics.** Settings → Devices & services → Vome → ⋮ →
Download diagnostics gives a file to attach to a bug report: the entry's
settings, the relay's state, the health score's headline and the switch
counts, with every key, token and secret already blanked.

## 0.3.68 — 20 October 2026

**Your health score survives a restart.** Home Assistant kept the last
health report only in memory, so every restart emptied the Vome health
score sensor until someone ran a new check — and a coding agent asking for
the score through Vome was told the home had none. The integration now
fetches the last finished report back from Vome when it starts (integration
0.9.53).

**A subscription whose switch is gone can be forgotten.** The integration
warned every half hour to remove such a subscription, and its own forget
action then refused it as unknown. It is accepted now.

## 0.3.67 — 20 October 2026

**No key can mint a Home Assistant token through Vome.** A coding-agent key
with only read access could have asked your home, through Vome, for a
long-lived Home Assistant token in your name, and then used it without Vome
in the middle: the command carried none of the words that mark a change.
Vome now refuses every credential-issuing command to every key, and so does
your home, so a mistake on our side could not reopen it. Unfamiliar commands
need the configuration permission rather than the read one (integration
0.9.52).

If you updated from a version before 0.3.64 (5 October), your personal key
was for a time in an owner switch's attributes, which Home Assistant's
history keeps for ten days by default and backups keep for good. Make a new
key on vome.io if anyone other than you can read your history or backups.
## 0.3.66 — 16 October 2026

An ESPHome build that fails, for instance because the YAML does not
validate, now comes back with ESPHome's error and a failed result instead
of running into a timeout, and a failed build can no longer be reported as
a success. Build output is no longer double-spaced. An agent can also
rename a file in your configuration folder (never configuration.yaml,
secrets.yaml or the database, and an existing file is only replaced when
asked), and look at, but not change, what is in Home Assistant's media
folder (integration 0.9.51). Stopping or starting an add-on through Vome
no longer gives up after 30 seconds while Home Assistant is still waiting
for it.

## 0.3.65 — 8 October 2026

Vome's tools now say what they do. From Home Assistant 2026.10, its own
MCP server offers them to the AI apps you connect, and an app takes a tool
that says nothing about itself to be one that can change and delete things
and reach outside your home, so a careful app asked before every lookup.
Looking is now marked as only reading; changing automations as staying
inside your home; controlling devices is still treated with the most
caution. The tools also stop writing a deprecation warning to your log on
2026.10 (integration 0.9.50).

## 0.3.64 — 5 October 2026

A switch you own no longer shows its webhook link among its attributes.
That link carries your account's personal key, and attributes can be read
by everyone who uses this Home Assistant, guests included, and are kept in
its history and backups. The link is still under Configure → the switch,
which only an administrator can open (integration 0.9.49).

## 0.3.63 — 5 October 2026

A Chat page: talk to your home with your own OpenRouter key. Ask which
lights are on or why something happened, control devices, and have
automations written. A new or changed automation is shown to you first
and only saved when you press Approve. Your messages go from this Home
Assistant to OpenRouter, only to providers that do not store or train on
them, and not through Vome; the key stays in the app and out of backups.
Locks, alarms, covers, valves and cameras are never the chat's to operate.
OpenRouter's free models are in the list too, for trying it without credit.

The same tools are offered to Home Assistant's own assistants as **Vome**
(integration 0.9.48), so Assist, the phone app and voice can use them:
tick Vome under your assistant's Control Home Assistant. Configure → AI
chat (or the Chat page) chooses what they may do: look, control devices,
change automations. Anyone who is not an administrator can only look.

The panel no longer gets wider than a phone's screen when it shows a long
line of code.

## 0.3.62 — 5 October 2026

End-to-end remote access now has the Vome door, held by your Home
Assistant itself (integration 0.9.47). Vome cannot
see an end-to-end session, so your home checks what Vome checks on your
usual address: a Vome sign-in, your door password, or the access you
chose (app access open, webhooks), and sends anyone else to the Vome gate.
It limits how often a stranger may try, blocks an address after five
failed logins in 15 minutes, keeps Vome's own sign-in cookie away from
Home Assistant, and reports all of it to your access log, with the
visitor's real address. Still off until Vome turns it on for your home.

## 0.3.61 — 4 October 2026

End-to-end remote access gets a new certificate when Vome switches the
certificate authority it uses, not only when the name changes or the old
one is about to expire (integration 0.9.46). Found on the test home: it
kept a Let's Encrypt staging certificate, which a browser refuses on
vome.io with no way past.

## 0.3.60 — 4 October 2026

End-to-end remote access no longer reads its certificate on Home
Assistant's event loop, which Home Assistant warned about (integration
0.9.45). It does not change what it does.

The integration's Configure menu has a Coding agent page: the free key
for Claude Code, Cursor and VS Code, with its permissions and the
commands to paste (Claude Code's side panes included), for installs
through HACS that have no Vome panel.

## 0.3.59 — 4 October 2026

Groundwork for end-to-end encrypted remote access (integration 0.9.43),
dormant until Vome turns it on for a home. When it is on, your home gets
its own certificate for an address under e2e.vome.io, with a key made in
and never leaving your Home Assistant, and connections to that address
are decrypted only here. Vome passes them on without being able to read
them. Nothing changes until then.

## 0.3.58 — 4 October 2026

A Vome-hosted home restored from a physical install keeps its add-on linked
to the house's original Vome connection. Asked to link again, the add-on now
says which connection that is (integration 0.9.42), so Vome can use it for
the hosted home's config files and ESPHome. Before, those tools said "no
component linked" on such a home. Nothing is re-pointed, and the reply
carries the connection's id, never its secret.

## 0.3.57 — 4 October 2026

A user marked "Can only log in from the local network" now stays local
when you reach Home Assistant through your Vome address (integration
0.9.41). Before, Home Assistant saw every request through Vome as coming
from inside the house, so such a user could sign in from anywhere if they
got past the Vome door. That includes the service logins Vome creates for
add-ons. Vome now refuses them at sign-in, on the live connection and on
signed camera links, and a refused sign-in leaves no working login behind.

## 0.3.56 — 4 October 2026

Cameras that stream over WebRTC can get a relay for when your phone and
Home Assistant cannot reach each other directly, such as on mobile data
or behind a carrier's NAT (integration 0.9.40). Vome issues this home a
login for a TURN server that lasts a day and hands it to Home Assistant,
which passes it to both the browser and go2rtc. Until Vome turns this on
for your home nothing changes, and cameras stream as before.

## 0.3.55 — 4 October 2026

Your coding agent can delete a file it no longer needs from the config
directory (integration 0.9.39). It deletes one file at a time, never a
folder. It refuses configuration.yaml, secrets.yaml and Home Assistant's
database outright, including through a link with another name. It stays
inside the config directory and out of `.storage`, like reads and writes.
It needs the same ha:files permission as editing files.

## 0.3.54 — 3 October 2026

The Coding agent page offers all four Claude Code panes in one command
(`vome-panes`), before the panes one by one.

## 0.3.53 — 3 October 2026

The Coding agent page offers all four of Claude Code's side panes, one
command each: automations, ESPHome, your home's health score (with a Fix
button on each finding) and a working dashboard with live states. The
bundled integration says 0.9.38, so it can be told apart from the one
before live states (0.3.52 carried them, still labelled 0.9.37).

## 0.3.52 — 3 October 2026

Live states for dashboards. When a dashboard pane in Claude Code (or any
client using Vome's MCP) shows this home, Vome can now ask the integration
to watch just the entities on show and send each change the moment Home
Assistant has it, over the link the integration already keeps, instead of
being asked for them every few seconds. It only reports states and never
changes anything, accepts entity ids and nothing else, and stops when the
dashboard closes. Works the same on a house linked to Vome and on a home
hosted by Vome.

## 0.3.51 — 2 October 2026

The Coding agent page offers Claude Code's second side pane beside the
automation one: the ESPHome pane, which maps the device Claude is working on
from its YAML (pins, sensors, what reacts to what) and shows a build or a
flash as it runs. One command each; both only read.

## 0.3.50 — 2 October 2026

A Home Assistant linked to a Vome account gets the same Claude Code steps on
the Coding agent page: create a key on the account, then one command in
Claude Code that asks for it. The page used to stop at "Open API tokens", and
its introduction promised a key and permissions below that were not there.

## 0.3.49 — 2 October 2026

The Coding agent page connects Claude Code in two steps instead of a JSON
block: a command to run in Claude Code (it installs Vome's connector and asks
for the key), then the key to paste. The JSON is still there for anyone who
prefers it, and the page offers the automation pane, which shows the
automation Claude is working on. Other agents are unchanged.

## 0.3.48 — 1 October 2026

The panel's CHAP page shows a local pair (two Home Assistants in your house,
Vome CHAP 0.2.1 or later) -- which one runs your home, whether the other
answers and is in step -- instead of "Not paired".

## 0.3.47 — 1 October 2026

**Security: the Vome panel answers only Home Assistant.**

The panel's port is not open to your network, but every app on the same Home
Assistant shares its internal network, and any of them could call the panel
directly — issue an agent key, unlink this install, add a LAN route —
without the Home Assistant sign-in that normally sits in front of it. The
panel now refuses anything that does not come through Home Assistant's own
ingress. Nothing changes for you: the panel opens from the sidebar as before.

## 0.3.46 — 1 October 2026

**Coding-agent keys now come in your agent's own format: OpenCode and VS Code
included.**

Agents don't share one MCP config file, and until now every one of them was
handed the block written for Cursor. OpenCode refuses that block outright
(its config has no `mcpServers`), and VS Code's `.vscode/mcp.json` wants
`servers` instead. If you made a key for OpenCode or VS Code and it never
connected, this is why — sorry.

- The Coding agent page (Issue a key, Replace key) shows the config for
  Cursor / Claude Code, VS Code or OpenCode: pick yours, copy, paste.
- For OpenCode it is `opencode.json` with an `mcp` block, `"type": "remote"`
  and `"oauth": false`. That last line matters: without it OpenCode tries to
  sign in with OAuth, which Vome doesn't use, instead of sending your key.
- A Home Assistant linked to a Vome account gets its keys from
  [vome.io → Account → API tokens](https://vome.io/account/api-tokens), which
  has the same picker. An existing key keeps working: only the file around
  it changes.
- In OpenCode, "SSE error: Non-200 status code (405)" usually means Vome
  turned the key away. Check that it is pasted whole and that it has access
  to this Home Assistant.

## 0.3.45 — 30 September 2026

- Camera stills cross the relay, so an agent that takes a snapshot can
  look at it.
