# Headless GPT-Live integration

The first question is whether the bridge can start a subscription call, send speech, delegate to the right Hermes thread and play the spoken result without Hermes Desktop. Upstream reports make this worth testing. They do not establish that a separate container has the interfaces it needs.

## Evidence to check first

- [Hermes PR 169089](https://github.com/NousResearch/hermes-agent/pull/169089) reports a real ChatGPT sign-in, Python `aiortc`, synthetic microphone input, client delegation and a spoken result. [PR 172944](https://github.com/NousResearch/hermes-agent/pull/172944) describes a recorded-audio probe using `speech.voice.live.create_webrtc_session`. These are test reports, not a packaged room client.
- [Hermes voice settings](https://github.com/NousResearch/hermes-agent/blob/05c4b8c8030fb4787fdbfdb7714df3bdd7e52973/apps/docs/content/en/user-guide/features/voice-mode.md#L329-L338) document `voice.gpt_live.auth: subscription`. The `auto` setting can fall back to paid API usage or Nous credits. Verify the actual route before a live test.
- [Hermes session setup](https://github.com/NousResearch/hermes-agent/blob/05c4b8c8030fb4787fdbfdb7714df3bdd7e52973/speech/voice/live.py#L8-L27) handles WebRTC negotiation. The [Desktop client](https://github.com/NousResearch/hermes-agent/blob/6f19e3e6b83cce6d1c9d3e2b66a478563d4a133f/apps/desktop/src/lib/voice-live.ts) handles media and client delegation. Check `frameless_bidi` framing and trace `session.delegation.created` through Hermes prompt submission to `session.commentary.append` against the target version.
- [Issue 148597](https://github.com/NousResearch/hermes-agent/issues/148597) discusses remote signalling. A function callable inside Hermes is not necessarily available to another process. Identify the supported boundary before relying on it. [Issue 171290](https://github.com/NousResearch/hermes-agent/issues/171290) discusses subscription support and quotas.

## Related work

[Hermes Talk](https://github.com/TheSmokeDev/hermes-talk/tree/7dca8badd5983627d52689fb867bd5bcf300bc47) has Echo audio support and a separate task-based GPT-Live path. The reviewed version did not establish that the Echo command uses that path. [echo-dots-2-hermes](https://github.com/andyching168/echo-dots-2-hermes/blob/main/server/echo_gpt.py) is a server-side WebRTC example, not proof of subscription support.

For later device experiments, [echo-dot-assist](https://github.com/Gamer92000/echo-dot-assist) retains vendor audio components. [pmaports-biscuit](https://github.com/liamtw22/pmaports-biscuit) explores replacing the operating system on a second-generation Echo Dot. Neither is a hardware requirement. Check the licence, network behaviour and recovery options before reuse.
