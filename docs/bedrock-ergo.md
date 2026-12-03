# Amazon Ergo through Bedrock

Optional alias `eaaf-ergo` routes through LiteLLM to `global.amazon.ergo-1.0` on
Amazon Bedrock. Enable `providers.bedrock.enabled` and set `providers.bedrock.region`
in the independent Core Helm chart. The Gateway additionally gates the alias on
`EAAF_BEDROCK_ENABLED=true`; its application policies still govern every call.

The router receives a dedicated ServiceAccount named `<release>-eaaf-core-litellm`.
Bind only this account to an AWS role permitting the Ergo inference profile and
the corresponding `amazon.ergo-1.0` foundation model. No static AWS key, Bedrock API
key, OpenAI key or Anthropic key is needed for Ergo. Work receives no AWS credentials.

Ergo is opt-in and disabled in the default local demo. The pinned router is LiteLLM
1.109.1. The output budget is 8,192 tokens because Ergo spends output tokens on
reasoning before the visible answer. The current non-streaming request timeout is
25 seconds; the AWS HTTP entry has a 30-second limit. Long tasks may time out and
must not be presented as supported long-running agent workflows.

The `global` cross-Region profile can process requests outside the source Region,
including outside the EU. It is not a Europe-only deployment. Hosted inference is
paid usage even though model weights have a free license. Prices and availability
must be checked at activation time. Core's existing cost counters are simulated.

References: [AWS model card](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-amazon-ergo-1-0.html),
[LiteLLM integration](https://docs.litellm.ai/blog/amazon-ergo-1-0),
[AWS pricing](https://aws.amazon.com/products/ergo/pricing/).
