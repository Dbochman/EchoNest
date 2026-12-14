# Getting Started with EchoNest

**[echone.st](https://echone.st)**

EchoNest is a shared music queue for your office, party, or listening group. Everyone adds songs, votes on what plays next, and listens together in real time.

## Signing In

1. Open the EchoNest link your host shared with you.
2. Click **Sign in with Google**.
3. You'll go straight to your friend's Nest if it's still available, or to the main queue. Select **Add a song** to open Search. You can also vote, jam, and comment without linking a Spotify account.

![The EchoNest tab offers Add a song and explains how to participate without Spotify.](images/add-a-song.jpg)

## Listening with Spotify (optional)

Spotify playback requires Premium and access to EchoNest's Spotify integration. Choose **Listen here** to join the Nest at its current position in this browser. You can start with Spotify closed. A paused Nest waits for the room to resume.

To listen together, join the same Nest and connect a separate Spotify Premium account for each listener. [Spotify allows one playback device per account](https://support.spotify.com/us/article/supported-devices-for-spotify/), so sharing an account can move playback from one listener to another.

Choose **Connect Spotify** if prompted. The browser player needs additional Spotify permissions, so you may need to authorize it once even if you previously linked a device. If your browser blocks autoplay, click **Enable browser audio**.

To listen on a phone or speaker instead, start music on that Spotify device and choose **Sync another device**. Choose **Keep browsing** or **Back to queue** to participate without sound. **Disconnect audio** stops syncing this tab.

## The EchoNest (Main Queue)

The main queue is called "The EchoNest." Bender draws on years of play logs from past sessions stored on the server.

The Throwback strategy (30% of auto-fills in the main queue) pulls songs that were played on the same day of the week from past sessions. If it's Wednesday, you get songs people queued on previous Wednesdays. They show up credited to whoever originally added them, with "(throwback)" next to their name -- so you'll see familiar faces resurfacing old picks.

The right side of the screen shows the queue. The currently playing song appears at the top with album art and the profile picture of whoever added it. Songs play in order, influenced by votes. When the queue runs low, Bender auto-fills it with recommendations.

### Preview Track

Below the now-playing area you'll see a preview of the next track Bender is considering. This is a low-effort way to shape the vibe without having to search for something specific. It has three buttons:

- **Spotify** -- opens the track in Spotify so you can give it a listen.
- **Queue** -- adds the track to the queue immediately.
- **Filter** -- skips this suggestion and shows you a different one. Tap through a few to browse what Bender has lined up.

## Adding Songs

There are a few ways to get music into the queue:

1. **Search** -- click the Search tab, type an artist or song name, and click a result to add it.
2. **Paste a link** -- paste a Spotify track, album, artist, or playlist link, YouTube link, or SoundCloud URL directly into the search box.
3. **Paste multiple tracks** -- select tracks in Spotify, copy them (Ctrl+C / Cmd+C), and paste the URLs into the search box. You'll see an "Add X Tracks to the Queue" option.
4. **Queue from the preview** -- if Bender is showing a preview track below now-playing, click its **Queue** button to add it directly.

## Voting

Each song in the queue has vote buttons:

- **Up** / **Down** -- moves the song higher or lower in the queue.
- **Jam** -- shows extra love for a song. Jam icons appear next to the track so everyone can see.
- **Remove** -- removes a song you added (or any song, if you're feeling bold).

## Comments

Click the comment icon on any song (in the queue or now playing) to leave a message. Comments show up next to the song for everyone to see.

## Bender (Auto-fill)

When the queue runs low, Bender kicks in and adds songs automatically. It picks from several strategies, weighted so you get a good mix.

### Main room strategies

| Strategy | Weight | What it does |
|----------|--------|-------------|
| Genre | 35% | Searches Spotify for tracks matching the genre of what's been playing. |
| Throwback | 30% | Resurfaces songs from past sessions played on the same day of the week. Credited to whoever originally queued them. |
| Artist Search | 25% | Finds tracks by artists who've collaborated with the current seed artist. |
| Artist Album Tracks | 5% | Songs from across the seed artist's discography. |
| Album | 5% | Other tracks from the same album as the seed. |

### Nests (user-created rooms)

Nests don't have play history, so Throwback is unavailable. The remaining strategies split its weight. If the Nest has a genre (either from its name or a seed track), the Genre strategy gets a bonus (+20%), so most auto-fills match the room's vibe. Each Nest name maps to a genre and seed track -- for example, "FunkNest" seeds off Parliament and favors funk, "ChordNest" seeds off Bill Evans and favors jazz.

### How seeding works

Bender picks its seed from the most recent signal it can find: the last song a human queued, then the last song Bender added, then whatever's currently playing. You can browse what Bender has queued up by tapping **Filter** on the preview track to cycle through suggestions, and **Queue** anything that catches your ear.

## Airhorns

Click the **Airhorn** tab and hit the airhorn button. You know what it does.

## Nests

Nests are separate listening rooms with their own queues. Think of them as breakout sessions -- the main queue keeps playing, and a Nest runs independently.

- **Build a Nest** -- creates a new room with a shareable 5-character code. You can optionally set a seed track to shape the auto-fill genre.
- **Join a Nest** -- enter a code to hop into someone else's Nest.
- **Back to The EchoNest** -- return to the main queue.

Each Nest has its own queue, votes, and now-playing state. You can provide a seed track url with a name to influence bender's suggestions.

## Desktop App (EchoNest Sync)

Want to stay synced without keeping the browser open? **EchoNest Sync** is a lightweight desktop app that keeps your local Spotify playing along with the session automatically.

Download for **macOS** or **Windows** from [GitHub Releases](https://github.com/Dbochman/EchoNest/releases), or install via Homebrew on macOS:

```bash
brew tap dbochman/echonest && brew install echonest-sync
```

Features include a menu bar tray icon with sync status, a floating **mini player** with album art and progress bar, airhorn toggle, search & add, and automatic reconnection. See the [echonest-sync docs](../echonest-sync/docs/getting-started.md) for setup details.

## Profile Pictures

Your profile picture comes from [Gravatar](https://gravatar.com) based on your Google sign-in email. To set one, create a free Gravatar account with the same email and upload a photo. If you don't have a Gravatar, you'll get a randomly generated monster avatar.

## Other Options

The **Other** tab has additional controls:

| Button | What it does |
|--------|-------------|
| **Listen here** | Joins playback in this browser. |
| **Sync another device** | Uses the active Spotify device. |
| **Reconnect Spotify** | Re-links your Spotify account (useful if playback stops working). |
| **Change Colors** | Cycles through nine color themes. |
| **Hide Shame** | Replaces everyone's profile pictures (including yours) with anonymous avatars. |
| **Skip Playing Song** | Skips the currently playing track. |

| **Clear Queue** | Removes all songs from the queue. Use with caution. |
| **Pause/Unpause Everything** | Toggles paused state for everyone. |

## Troubleshooting

**Songs aren't playing automatically.**
Choose **Listen here** in a browser that supports protected media. Check for **Enable browser audio**. If you prefer to use the Spotify app, start music there and choose **Sync another device**. Spotify may limit access even if you have Premium.

**The queue is paused and there is no audio.**
Unpause Playback Once something is in the queue, Bender will start auto-filling with related tracks to keep the music going.

**Queue elements are flickering or buttons aren't responding.**
Hard-refresh your browser (Cmd+Shift+R on Mac, Ctrl+Shift+R on Windows). This clears cached scripts and re-establishes the WebSocket connection.

**Playback is out of sync.**
If playback stays out of sync, choose **Disconnect audio** and then **Listen here** to rejoin at the Nest's current position.
