<a href="assets/icons/"><img align="right" src="assets/icons/icon.svg" width="96" height="96" alt="Hermes Voice Bridge icon set"></a>

# Hermes Voice Bridge

Talk to your existing Hermes agent through inexpensive, programmable speakers in different rooms. Each device listens locally for a wake word. Once activated, GPT-Live handles two-way speech and Hermes answers questions, uses tools and applies its usual approval policy. Home Assistant is optional.

**Status: design only.** The [first milestone](docs/design.md#first-milestone-prove-the-bridge-before-buying-hardware) tests whether a headless Docker bridge can use an existing ChatGPT subscription and delegate to unmodified Hermes. A browser will stand in for the room hardware. No live call has been verified in this project.

## Start here

- [Design and acceptance checks](docs/design.md) define the agreed behaviour, including interruptions, memory, room handoffs and timeouts.
- [Local admin UI](docs/admin-ui.md) describes a future milestone for managing physical speakers and checking connectivity.
- [Visual design guide](DESIGN.md) shows the Aurora Gold palette, room controls and microphone privacy indicators in light and dark themes.
- [Glossary](GLOSSARY.md) distinguishes a live voice connection from a room conversation.
- [Why GPT-Live speaks for Hermes](docs/adr/0001-gpt-live-speaks-for-hermes.md) explains which system handles requests.
- [Headless integration research](docs/research/headless-gpt-live.md) and [voice timing research](docs/research/voice-provider-timeouts.md) describe what upstream has demonstrated and what still needs testing.

## Privacy and access

Local wake detection does not make an active call private. During a live connection, GPT-Live receives audio. In the first release anyone within earshot could use the configured Hermes account, including its memory and permitted tools. Separate room histories do not isolate permissions. [Speaker recognition](docs/research/speaker-recognition.md) is a future option, not authentication.
