# KFT-Events

This is an automated fetcher to grab events from playriftbound.com for a specific location and store ID then pushes that info into Discord and displays it on a website if needed.

## One Piece events

One Piece events are listed by hand in `onepiece_events.json`, one line per event. `start` is Calgary time, 24-hour clock. The `url` is the event's Bandai TCG+ page and must be different for every event.

- Add an event: copy a line and change it. It shows on the website after the next run, and on Discord 14 days before it starts. New Discord posts only go out from 9am to 9pm Calgary time.
- Change an event: edit its line. The Discord post is updated.
- Cancel an event: delete its line. The Discord post changes to "no longer listed" after 3 runs.
