# Hermes Voice Bridge design

## First milestone: prove the bridge before buying hardware

Run the bridge in a headless Docker container without Hermes Desktop. Use a temporary browser client as the microphone and speaker for two simulated rooms. The bridge must establish the GPT-Live connection through Hermes's existing ChatGPT subscription. A browser that connects directly to GPT-Live would not prove that a simple room device can work.

First, speak a request, hear the reply and interrupt it. Verify that Hermes handles a factual question and a harmless tool call. Then check that:

- A slow tool call outlasts the voice silence timeout without a hangup. The user can still speak, hear progress and receive the result.
- Reconnecting resumes the same room conversation. A fresh thread can recall a retained fact through Hermes's Hindsight integration without inheriting the old transcript.
- Two rooms keep independent threads. An explicit handoff moves the intended thread, updates the room context and lets the user return to the displaced thread. Late replies stay with the originating thread.

Record which checks ran end to end and which used simulations. A simulated provider cannot establish subscription compatibility. Physical wake-word detection and room acoustics need separate device tests.

## Future milestone: local admin UI

Start with file-based configuration. The temporary browser client simulates room hardware, so the first milestone needs no admin panel. When we integrate physical speakers, add a protected [local admin UI](admin-ui.md) for room assignments, live device status and connectivity diagnostics.

## Hermes compatibility

The bridge must work with an unmodified Hermes installation and without Hermes Desktop running. Keep bridge code in this repository and reuse Hermes's authentication and delegation mechanisms. If an interface is missing, document the exact gap and assess a plugin or an upstream change before making either a dependency.

## Voice and delegation

GPT-Live handles greetings, acknowledgements and clarifications. It passes substantive questions and requests to Hermes, including general knowledge questions. See [ADR 0001](adr/0001-gpt-live-speaks-for-hermes.md) and [Hermes voice mode](https://hermes-agent.nousresearch.com/docs/user-guide/features/voice-mode).

When the user speaks over the voice, GPT-Live pauses playback to listen. GPT-Live or Hermes interprets the user's intent in context. GPT-Live can handle a conversational interruption directly. Changes to delegated work and all tool use go through Hermes. The bridge detects the wake word locally but has no command keywords. Example phrases in this document are not required wording.

## Voice service and cost

The first release uses GPT-Live exclusively through Hermes's existing ChatGPT subscription authentication. It requires no separate OpenAI API key and never falls back to a paid API. If the subscription limit is reached or the service is unavailable, the device plays a short local alert that does not depend on GPT-Live.

Keep room coordination and device audio independent of the voice engine so another engine can be added later. Verify subscription access from the headless bridge before relying on it.

## Wake word and audio privacy

The user can say the wake word and the request in one breath, without waiting for a tone. The device detects the wake word locally and shows a subtle visual indicator while listening for the request. It buffers the request locally while GPT-Live connects, then sends the buffered speech in order before continuing with live audio. The first words must not be lost or repeated.

The device sends no ambient audio to the cloud before activation. Neither the device nor the bridge saves permanent audio recordings. Both discard temporary audio as soon as it is delivered or the connection attempt ends.

## Access and approvals

Hermes decides when approval is required. The bridge neither adds approval requirements nor grants approval on the user's behalf. A voice match is never an approval.

The first release must work without voice enrolment or separate permissions for household members and guests. In this mode, anyone within earshot can make requests under the configured Hermes account. Hermes may answer private questions or perform permitted actions without asking for confirmation.

## Conversation continuity and long-term memory

When either model recognises a request to hang up, or the silence timer expires, the bridge closes the live voice connection, stops cloud audio transmission and returns the device to local wake-word detection. The room conversation remains available. A normal wake resumes that room's own conversation if it is still current. Continuing another room's conversation requires an explicit handoff request.

The bridge keeps the live voice connection open while Hermes works, even during a slow tool call. The user can keep talking, interrupt the voice, redirect the task or cancel it. The voice gives brief progress updates and speaks the result. Progress updates do not start the silence timer. See [voice connection research](research/voice-provider-timeouts.md) for provider limits that still need testing.

When Hermes finishes or pauses for user input, the silence timer starts after the speaker finishes playing the answer or question. The default is 15 seconds, configurable. This also applies when Hermes asks for approval. Silence never grants approval. Hermes alone decides how long the approval request remains open, independently of the voice connection and the room conversation's inactivity window.

Hanging up does not cancel delegated work. If the user hangs up, switches conversations or loses connectivity, Hermes keeps the result in the original thread. The bridge must not speak it into a different conversation. Wing notifications are the preferred fallback if supported.

Each conversation has its own configurable inactivity window, 30 minutes by default. After expiry, the next normal wake in that room starts a fresh Hermes conversation. Expiry stops automatic resumption; it does not delete chat history or clear long-term memory.

Hermes handles recall and retention through its configured memory provider, including Hindsight. The bridge must preserve the profile's usual memory behaviour across conversations without connecting directly to Hindsight or maintaining a separate memory store. A fresh conversation can recall a retained preference without inheriting the previous transcript.

## Hybrid room coordination

For each request, the bridge gives GPT-Live and Hermes the room name and device identity of the speaker that picked up the request. After a handoff, new requests carry the destination room and device, even though the conversation started elsewhere. The models decide whether location matters. The bridge does not translate requests into room-specific actions.

The first release targets one hybrid behaviour: independent room conversations with explicit handoffs. For example, saying "Continue the kitchen conversation" in the office should resume the same Hermes thread, without merging it with office history. Other rooms retain their own threads. All rooms using the same profile share its long-term memory.

One live voice connection at a time is sufficient for the first release. If several devices hear the same wake, the bridge selects one to respond. A distinct wake in another room switches the active audio device but does not by itself transfer the conversation. Replies and approvals belong to the thread that originated them, not whichever device woke most recently.

### Handoff and return

A handoff moves the conversation rather than copying it. After a kitchen-to-office handoff, the next ordinary wake in the kitchen starts a fresh conversation. The office resumes the transferred thread. Its previous thread becomes a background conversation with its own inactivity timer. Activity in the transferred thread does not extend that timer.

Before the background conversation expires, saying "Go back to our previous conversation" in the office restores it and puts the displaced thread in the background. After the configured timeout, 30 minutes by default, the expired thread is no longer eligible for this shortcut. Expiry does not delete it from Hermes or change long-term memory.

Simultaneous live calls are a separate capability. Before enabling them, verify provider support and test that audio, late replies, cancellations and approval prompts reach only the intended conversation and device.

## Optional speaker recognition and guest access

These features do not block the first release. If enabled, the goal is normal Hermes access for recognised, authorised household members and an isolated conversation for everyone else. A guest must not inherit household history, memory, tools or a path to delegate to Hermes.

Before offering this mode, test whether GPT-Live can answer independently in an isolated session. Measure false matches, missed matches and added delay for short requests, background noise and changes of speaker. See [speaker recognition research](research/speaker-recognition.md).
