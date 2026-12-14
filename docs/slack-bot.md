# EchoNest for Slack

EchoNest Lounge owns one Slack app. Each participating workspace installs its own copy through Slack OAuth. Everyone follows the main Nest on echone.st, and each listener controls their own Spotify Connect device. The linking browser can close once the member confirms in Slack.

## Workspace installation

Choose **Add to Slack** on the EchoNest installation page, select your workspace and approve the requested permissions. Existing installations can use the same page to enable channel announcements and audio attachments. Workspace app policies may route the request to an admin. [Install EchoNest](https://echone.st/slack) · [Slack installation and distribution](https://docs.slack.dev/app-management/distribution/)

To choose an announcement channel, open it in Slack and run `/invite @EchoNest` or choose **Add apps** from the channel details. Repeat for each public or private channel that should receive the feed. Remove EchoNest from a channel to stop its feed.

| Channel event | What members see |
| --- | --- |
| Track starts or joins the queue | A single row with the title, artist and available album cover. Queue additions credit the contributor, with Bender as the default. |
| Queue edit | A notice when a track is removed or changes position, or when the queue is cleared. |
| Skip | ⏭️ The member who skipped the track, followed by its **title** and **artist**. |
| Pause or resume | ⏸️ or ▶️ and the member who changed playback. An accepted state change produces one announcement per invited channel. |
| Airhorn | 📯 The member who sounded the horn and a **Play** link to the clip. Members can also play the attached audio inside Slack when the workspace permits file uploads. |

Browser actions use the member’s EchoNest handle. Slack actions use the name supplied by Slack, with “A Slack member” as the fallback. Command replies and individual listening status are private.

## Member commands

Open EchoNest’s **Home** tab to see the current track and its artwork above the next ten queued tracks. Choose **Queue** to browse further or **Now Playing** to refresh. Anyone in an installed workspace can use the shared queue and room controls before connecting a personal Spotify account.

To hear the room, start playback on your preferred Spotify Connect device and choose **Connect Spotify** in Slack. Authorize in the browser, then paste the one-time `/echonest listen <code>` command back into the same workspace. Check **Now Playing** for your sync status. Next time, choose **Listen** to rejoin on your active device.

Queue start times are estimates displayed in your device’s local time. Opening Home or refreshing the queue recalculates them after skips and reordering. Estimates resume once playback continues after a pause.

| Command | Result |
| --- | --- |
| `/echonest now` | Current track, available album art and your own sync status. Also works as `/echonest` or `/echonest status`. |
| `/echonest skip` | Request an immediate skip for everyone. The **Skip track** button asks for confirmation and applies only to the track shown. |
| `/echonest pause` | Pause playback for everyone in the main Nest. The **Pause room** button changes to **Resume room**. |
| `/echonest resume` | Resume the main Nest from its paused position. Also accepts `/echonest unpause`. |
| `/echonest queue [page]` | Browse the queue in playback order, ten tracks per page. |
| `/echonest add` | Open a form for a Spotify track link or URI. The confirmation appears in Home. |
| `/echonest add <track link or URI>` | Add the track directly and receive a private confirmation. |
| `/echonest connect` | Opens a five-minute Spotify authorization link. Start music on your preferred device, then paste the one-time command into the same Slack workspace. |
| `/echonest listen` | Rejoin with your saved Spotify connection, or begin pairing on first use. The listener waits during room pauses, podcasts and tracks from other sources. |
| `/echonest stop` | Stop following. Spotify continues locally and your saved connection is available for the next session. |
| `/echonest disconnect` | Stop following and delete your stored Spotify grant for this workspace. |
| `/echonest help` | Display the command list. |

Sessions last up to four hours. Joining starts the track at the Nest’s current position. During playback the worker checks each active listener about once a second and seeks when the reported position differs by more than one second. It gives Spotify three seconds to apply a seek before sending another. The worker honors Spotify’s rate-limit cooldown across Slack listeners. Changing the active device ends the session. Run `/echonest now` for playback status.

Each listener needs an eligible Spotify Premium account and an active device. All workspaces share the EchoNest Spotify app and its access tier. Personal tier permits the owner plus five allowlisted accounts. [Spotify User Management](https://developer.spotify.com/personal/documentation/web-api/concepts/user-management)

## Operator setup

1. In the [Slack app console](https://api.slack.com/apps), create an app from the [manifest](../slack-manifest.yaml) in **EchoNest Lounge**. For initial registration, omit the `settings.event_subscriptions` section until the HTTPS service is answering challenges. Keep the slash command and Slack OAuth redirect URLs from the manifest. [Slack manifest guide](https://docs.slack.dev/app-manifests/configuring-apps-with-app-manifests/)
2. Save the app ID, client ID, client secret and signing secret from **Basic Information** in 1Password. Supply them to the web and player services as `SLACK_APP_ID`, `SLACK_CLIENT_ID`, `SLACK_CLIENT_SECRET` and `SLACK_SIGNING_SECRET`. Generate a separate Fernet key with `cryptography.fernet.Fernet.generate_key()`, store it in the password manager and supply the same value as `SLACK_TOKEN_KEY` to both services. Keep that key across deployments so existing grants can be read.
3. Use EchoNest’s existing Spotify client credentials in both services. Slack listeners use the same registered Spotify callback as browser listeners, `https://echone.st/authentication/spotify_callback`. A single-use state value routes each Slack listener back to their workspace pairing. The bot requests `user-read-playback-state` and `user-modify-playback-state`. [Spotify authorization code flow](https://developer.spotify.com/personal/documentation/web-api/concepts/authorization-code-flow)
4. Deploy the web and player services with the settings above and the existing authenticated Redis service. Set `HOSTNAME` in private YAML or `ECHONEST_HOSTNAME` in the environment to the public hostname. Verify that `/health` succeeds and `/slack` shows **Add to Slack**. A 404 at the install page indicates incomplete bot configuration or an older web deployment. [EchoNest deployment reference](deployment-reference.md)
5. Apply the full manifest. Enable App Home, route interactivity to `https://echone.st/slack/actions`, and subscribe to the Home, uninstall, and channel membership events in the manifest at `https://echone.st/slack/events`. Each workspace installs from the EchoNest install page. The app uses `chat:write` to post and `channels:read` and `groups:read` to discover its public and private channel memberships. The `files:write` permission lets EchoNest attach airhorn audio. Existing workspaces can approve it by choosing **Add to Slack** again. An upgrade recognizes channels that already include EchoNest and preserves listener connections. Use **Manage Distribution** for other workspaces. [Slack event verification](https://docs.slack.dev/apis/events-api/using-http-request-urls/) · [Slack distribution](https://docs.slack.dev/app-management/distribution/)

## Verify a pilot

Install in the Lounge and one consenting second workspace. Run `/echonest now` in both. Have two allowlisted Premium members each start a different device, connect and compare the playing track and audible offset. Skip and pause the Nest, then stop following from one workspace and check the other device keeps following. Uninstall from the pilot workspace and confirm the Lounge installation still answers commands.

The app verifies signed Slack request bodies and rejects stale timestamps. Redis holds encrypted Spotify grants scoped by workspace and member. The four-hour session limit applies to following playback. Grants remain available for rejoining until disconnect or workspace uninstall. Pending pairing records expire in five minutes. Keep callback query strings, command bodies, pairing codes and tokens out of access and debug logs. [Slack request verification](https://docs.slack.dev/authentication/verifying-requests-from-slack/)

Run `python3 -m pytest -q test/test_slack_app.py` for the isolated integration suite.
