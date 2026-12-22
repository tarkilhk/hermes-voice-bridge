# Local household speaker matching

CPU-only matching is feasible inside a Docker bridge that already receives audio. The [sherpa-onnx example](https://github.com/k2-fsa/sherpa-onnx/blob/master/python-api-examples/speaker-identification.py) defaults to one CPU thread and averages voice embeddings from each person's enrollment clips. The [release API](https://api.github.com/repos/k2-fsa/sherpa-onnx/releases/tags/speaker-recongition-models) lists `nemo_en_speakerverification_speakernet.onnx` at 23,411,863 bytes. That is the model file size, not runtime memory or a latency benchmark.

The [example's matching code](https://github.com/k2-fsa/sherpa-onnx/blob/master/python-api-examples/speaker-identification.py#L220-L260) calls `manager.search` with a threshold and reports `unknown` if no name qualifies. It need not assign every visitor a household name. The example's default of `0.6` is not a validated household threshold.

The example checks voice similarity, not whether the speaker is live. A recording of an enrolled voice could match. For short commands in background noise, the example gives no minimum reliable duration or error rates. Both missed matches and wrong names remain possible.
