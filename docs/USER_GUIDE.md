# 📍 SpotBot User Guide

*How to turn the reels your friends share into actual plans — no commands to memorize.*

SpotBot lives in your Discord server. You paste an Instagram link; it figures out
the place, posts a card everyone can vote on, and when enough people are in, it
puts the outing on the server calendar. That's the whole idea. Here's everything
in detail.

---

## 1. Save a spot (the only thing you *have* to know)

**Paste an Instagram reel or post link — or a TikTok — into any channel.** That's
it. No command, no setup.

What you'll see:
1. ⏳ appears on your message — SpotBot picked it up
2. A status reply: *"🔎 Reading that reel — caption, audio, and location. Takes ~30s…"*
3. The status message **turns into a spot card**: the place's name, a thumbnail,
   what kind of spot it is, when it's happening (if it's an event), a map link —
   and voting buttons

SpotBot reads more than the caption: it **listens to the audio** (lots of reels
say the venue out loud without writing it) and can read **text typed over the
video**. If a time like "this Friday 8pm" is mentioned, the card shows the real
date.

**Where pasting works:** every channel SpotBot can read, plus DMs — unless your
server picked one **reels channel** in `/setup`, in which case only that channel
(and threads inside it) captures. DM captures go to your own private stash
instead of the server's list.

> 🔇 Don't want captures in a channel (e.g. #serious-talk)? A mod runs `/mute`
> there. Run it again to turn capture back on.

### Setting up a server — `/setup` (about 30 seconds)
Someone with **Manage Server** runs `/setup` and gets a private three-step form:
1. **Reels channel** — pick one, tap **➕ Create #spot-drops**, or keep **Every channel**
2. **📍 Home city** — e.g. "Long Beach, CA" (used for distance on cards)
3. **✅ Save**

Nothing else changes: saved spots, votes and plans stay put, and running `/setup`
again only changes what you change. Everyone else who runs `/setup` sees how the
server is set up.

### If a capture fails
Some reels are private, deleted, or Instagram is being Instagram. You'll get an
honest message plus two buttons:
- **🔁 Retry** — often works on the second try
- **✍️ Add manually** — a tiny form (place name + the vibe) so the spot gets saved
  anyway. Your paste is never wasted.

---

## 2. Vote (this is where the magic starts)

Every spot card has buttons:

| Button | What it does |
|---|---|
| 👍 **Want to go** | Puts your name on the card — it literally shows *"Who's in: nick, sam, jo"* |
| 👎 **Not for me** | Takes your name back off |
| ✨ **Add suggestions** | SpotBot posts up to 3 *similar* saved spots as new cards |
| ✏️ **Edit** | Fix a wrong venue name or vibe — a form opens pre-filled, anyone can correct it |
| 🗑 **Remove** | Deletes the spot (mods only) |

You can't double-vote — tapping 👍 twice still counts once. Changing your mind is
always allowed.

## 3. Lock it in → it's on the calendar

When enough people tap 👍 (**3 by default**), SpotBot announces:

> 🎉 **3 people want Casa Loma** — lock it in as a server event?

Tap **📅 Lock it in** and SpotBot creates a real **Discord Scheduled Event**:
- If the reel mentioned a date/time, it uses that
- Otherwise it defaults to **next Friday, 7pm**
- The event's location is a map link, so nobody asks "wait, where is it?"

Everyone in the server can hit "Interested" on the event and get Discord's own
reminders. Chat → calendar, no organizer required.

---

## 4. Plan an outing from the chat — `/plan`

You've been chatting: *"I'm starving" · "something cheap" · "tacos??"*. Type:

```
/plan
```

SpotBot reads the recent conversation, posts a **"Here's what I heard"** card
(vibe, area, budget, when), opens a thread, and drops its best picks from your
group's saved spots — each as a votable card. Keep chatting and `/plan` again to
refine.

Three things make the picks smarter:
- **Say a place by name** ("Casa Loma was so nice") → it's 📌 pinned to the top.
- **Say where you are** ("I'm in Long Beach" / two people in different places)
  → picks rank by distance, or by the *midpoint* between you.
- **Places you actually went** (confirmed after an event) outrank never-tried ones.

**Know exactly what you want?** Search directly:

```
/events late night tacos
/events somewhere chill for a date
```

## 5. The rest of the toolbox

| Command | What it does |
|---|---|
| `/setup` | Pick the reels channel and home city *(Manage Server)*; everyone else sees the explainer and current settings (only you see it) |
| `/browse` | Flip through saved spots — narrow by kind (🍽️ 🍸 🎶 …), **area** (start typing; it suggests your server's areas) and **when** (📅 has a date / 🗓️ no date yet) |
| `/catalog` | The leaderboard — your server's top-voted spots |
| `/digest` | One-message summary: spot count, top picks, nights out |
| `/weekly-digest on\|off` | Same summary, posted here automatically every Friday morning |
| `/share` | The link to your server's public catalog web page |
| `/app` | Your personal link to the SpotBot phone app: your spots, Going / Maybe / Can't, a "find a time" poll, and **Invite friends** (anyone can RSVP from that link, no Discord needed). Only you see it; don't share it. On Android, install it from the browser menu and SpotBot shows up in Instagram's share sheet |
| `/feedback bug` / `/feedback idea` | Tell the team what broke or what you'd like — a short form, saved without your name |
| `/survey` | The 2-minute usability survey (10 statements, tap 1–5) for study participants; add the code you were given, e.g. `/survey participant:P3` |
| `/privacy` | What SpotBot keeps about your server, where it goes, and who can see it — plus a delete-everything button *(Manage Server; in DMs, for your own saved spots)* |
| `/mute` | Toggle capture off/on in the current channel *(mods)* |
| `/suggestions on` | Let SpotBot chime in (in a tidy thread) when the chat sounds like "we should go out" *(mods)* |
| `/help` | The quick how-to card |

**The share page:** your server's whole catalog also lives on a web page — spots,
votes, who's in, map links — that you can send to friends who aren't on Discord.
Ask whoever runs the bot for the link.

---

## 6. Good to know

- **First time in a server?** After the first-ever card, SpotBot posts a one-time
  tip explaining votes → calendar. That's the only time it explains itself
  unprompted.
- **Privacy:** the AI that reads reels runs on the host's own machine — captions
  and audio never go to some company's cloud. Only the URLs you paste are fetched.
- **It's your group's taste, not ads.** SpotBot only ever suggests spots *someone
  in your group saved*. The more reels you paste, the smarter `/plan` gets.
- **Speed:** a capture takes ~20–45 seconds depending on the host machine — it's
  rendering the page, listening to the audio, and running a local AI. The status
  message keeps you posted.

## 7. When something looks wrong

| You see | What it means |
|---|---|
| 🔒 "That reel is private or needs a login" | Instagram won't show it without an account. Retry if it's public; otherwise Add manually. |
| 🚫 "That post is gone" | Deleted, or the link is wrong. Check the link. |
| ⏱️ "The site took too long" / "took too long to read" | Instagram/TikTok was slow, or the video is long. Retry usually works. |
| 📶 "I couldn't reach the site" | A network blip. Retry in a minute. |
| 🤷 "I couldn't find a caption, spoken words or on-screen text" | Nothing to read in the post. Add manually — a name and the vibe. |
| 🤔 "doesn't look like it's about a place" | SpotBot thinks it's not a spot (an ad, a music clip). Add it yourself if it is. |
| 🔎 "couldn't tell which place it's about" | It read the post but no venue was clear. Add manually if you know it. |
| 📅 "That event has already happened" | It's in the past, so it wasn't saved. |
| 😵 "Something broke on our side" | A SpotBot bug. Retry; if it repeats, `/feedback bug`. |
| ⚠️ "N of M links didn't make a spot" | Some links in a paste worked; the list says why each other one didn't. |
| ⚠️ "SpotBot's catalog isn't answering" | The host's admin app is down — ping your server's bot owner. |
| Card has "no fixed date" | The reel never mentioned a time. It's saved as an idea, not an event. |
| Suggestions feel empty | The catalog is young — paste ~10 reels and try again. |

*Happy hunting. Every reel you paste is a night out waiting to happen.* 🌃
