# Local admin UI

Add a lightweight, protected local web UI when we integrate physical speakers. [Milestone 1](design.md#first-milestone-prove-the-bridge-before-buying-hardware) uses file-based configuration. Its temporary browser client simulates a microphone and speaker, not an admin panel.

Limit access to authorised administrators. Keep credentials out of the browser, including diagnostic responses. Exclude recordings, transcripts, conversation history, memory management and approvals. See the [visual design guide](../DESIGN.md).

## Acceptance checks with simulated devices

### High priority

- Connect two speakers, assign them to different rooms and change one assignment. Check that only the selected speaker changes rooms.
- Drive one speaker through `idle`, `listening`, `thinking`, `speaking` and `offline`. Check that its live state updates independently of the other speaker.
- Show cloud microphone transmission separately from device state. While `listening`, simulate local buffering, then send audio to the local bridge only. Both should show "Not sending mic audio to cloud". Switch to "Sending mic audio to cloud" when the bridge starts sending audio to GPT-Live. If reports are missing or stale, show "Cloud mic status unknown" until fresh data arrives.
- Fail and restore the bridge's connections to Hermes and GPT-Live independently. Check that diagnostics identify the affected service without exposing credentials.
- Verify that an unauthorised client cannot read device status or change settings.

### Medium priority

- Discover and pair a simulated speaker. Change its volume, play test audio and adjust wake word sensitivity. Verify that only the selected device receives each command.
- Change the [two timeouts](design.md#conversation-continuity-and-long-term-memory) independently. Let the voice silence timer expire after playback. The live voice connection closes, but the room conversation remains available. Let the conversation inactivity window expire. The next normal wake starts a fresh conversation.

## Separate hardware checks

Discover and pair a physical speaker. Confirm its room assignment, audible test playback, volume changes and wake word response at different sensitivities. Compare the live state and microphone indicator with actual device activity and the bridge's outgoing cloud audio traffic during local wake detection, a request, hangup and disconnection.