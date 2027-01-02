# Changelog

All notable changes to this project are documented here. Every entry mirrors
the GitHub Release notes semantic-release generates from Conventional Commits,
and is written into this file by the release-prep pull request: `main` is
pull-request-only, so the release job cannot commit here. Follows
[Keep a Changelog](https://keepachangelog.com) and
[Semantic Versioning](https://semver.org).

# [0.43.0](https://github.com/baselithcore/baselithcore/compare/v0.42.1...v0.43.0) (2026-10-06)


### Bug Fixes

* harden shutdown, startup, agent defaults and the HTTP contract for production ([4f45068](https://github.com/baselithcore/baselithcore/commit/4f45068f274060c6d6237393c59727f8d5e83d2a))
* **llm:** prompt-coerce tool calls for vLLM servers without a tool parser ([8153520](https://github.com/baselithcore/baselithcore/commit/8153520c85adbf7faf56286fafc0d13895bc00d7))
* **llm:** refuse coerced tool calls hidden in unterminated reasoning ([7d4a256](https://github.com/baselithcore/baselithcore/commit/7d4a2560318cab2961fa24e8162250b71e4e4ecf))
* **mcp:** keep collision suffixing linear in the number of keys ([60fde5e](https://github.com/baselithcore/baselithcore/commit/60fde5eda41519d75fcabe5d120dcdd6c658e128))
* **mcp:** never keep an unsanitized structuredContent key on collision ([ed44f88](https://github.com/baselithcore/baselithcore/commit/ed44f8801176b0beb5e7c9ffcb650eb47caad315))
* **plugins:** compare plugin core bounds with the public core release ([f944166](https://github.com/baselithcore/baselithcore/commit/f9441660d9ca34c07f10253df53026449cf408b1))
* preserve verified plugin frontend builds ([6be2428](https://github.com/baselithcore/baselithcore/commit/6be2428199beaaecba19f059bfad6cb28197fae0))


### Features

* **agent:** continue a conversation and stream typed run events ([df060af](https://github.com/baselithcore/baselithcore/commit/df060af25400b5155812de6ed5e2f268e0c959d3))
* standardize docling ingestion and bge embeddings ([25d1a05](https://github.com/baselithcore/baselithcore/commit/25d1a05f27a427021c6a095b68c4440523dcd39d))
* typed API responses, broader SDKs and untrusted history ([eee99f5](https://github.com/baselithcore/baselithcore/commit/eee99f59d3f871942369b34d702b6df9c2190c4b))

## [0.42.1](https://github.com/baselithcore/baselithcore/compare/v0.42.0...v0.42.1) (2026-10-04)


### Bug Fixes

* **templates:** ship starter requirements as .tmpl so they are valid manifests ([8d0c93c](https://github.com/baselithcore/baselithcore/commit/8d0c93c73076e20e27d4943a827f29ab643a2790))

# [0.42.0](https://github.com/baselithcore/baselithcore/compare/v0.41.0...v0.42.0) (2026-10-04)


### Bug Fixes

* **compose:** rerank TEI survives its warm-up; batch budget on both servers ([1858452](https://github.com/baselithcore/baselithcore/commit/18584521b7ca2f3b19ef9118663b69140faf90f3))
* **config:** check the .env descriptor that is parsed, refuse symlinks ([3fef8f5](https://github.com/baselithcore/baselithcore/commit/3fef8f5e067dd4f23ed32eb80b075f2b3ff3f5e3))
* **config:** load a working-directory .env only when this user owns it ([c03b39a](https://github.com/baselithcore/baselithcore/commit/c03b39acd1991fd3c30327bc97de773615ec9678))
* **config:** never block importing core.config on a FIFO .env ([dbfacd8](https://github.com/baselithcore/baselithcore/commit/dbfacd89f0bb8ba53969ecef6758123a02e1018f))
* **deps:** publish plugin-compat as an extra; setuptools in the test group ([9101c9f](https://github.com/baselithcore/baselithcore/commit/9101c9fa43b5db6f2df397785ad0eb5b4c8a2a49)), closes [#104](https://github.com/baselithcore/baselithcore/issues/104)
* **deps:** pypdf 6.19.0 for eight HIGH advisories ([a2a3e3f](https://github.com/baselithcore/baselithcore/commit/a2a3e3feb9a87071122b1144608dce991eab6eed))
* **dist:** make a pip-installed baselith-core work outside the repository ([e62b516](https://github.com/baselithcore/baselithcore/commit/e62b5162e313cefbbaa2af52b6a6e796643b9510))
* **helm:** rerank TEI never became ready — size it from the warm-up peak ([5f5fbe1](https://github.com/baselithcore/baselithcore/commit/5f5fbe142797915ba5e9b0d4b81df75842c21cb0))
* **helm:** size the TEI pods from measured memory ([6551314](https://github.com/baselithcore/baselithcore/commit/655131499ffa6d5148993160185d63c2d0917153))
* **image:** copy build_support and templates into the app stage ([9913baa](https://github.com/baselithcore/baselithcore/commit/9913baab078788f4030123bbcb32f94ea9b21caa))
* **image:** copy the build hook into the app stage; link converted-only weights into main ([d8f6e57](https://github.com/baselithcore/baselithcore/commit/d8f6e57c843cf4e5efee46b12e8b66e3884dbe06)), closes [#104](https://github.com/baselithcore/baselithcore/issues/104)
* **plugins:** name the plugin-compat extra when a plugin misses a library the core no longer installs ([d4f2a04](https://github.com/baselithcore/baselithcore/commit/d4f2a04ac251f114a52555ab24c74ddd5b1cde77))
* **security:** drop exec and urllib from the installed-wheel smoke ([609af8c](https://github.com/baselithcore/baselithcore/commit/609af8c88b941385544698870ebc5a138b720f40)), closes [#104](https://github.com/baselithcore/baselithcore/issues/104)
* **security:** harden metrics, quotas, RLS, plugin updates, connectors, inference and the deploy perimeter ([64a4f66](https://github.com/baselithcore/baselithcore/commit/64a4f665b4f93646156cdb0f0075f3d40106eb02))
* **security:** set the edge error-page headers from $uri maps; parse HTML in the CSP test ([3fc29e9](https://github.com/baselithcore/baselithcore/commit/3fc29e9cfc5f1e2c6b1be16d104208c028f009cd))


### Features

* **core:** core.nlp goes remote with the inference services; ML_RUNTIME=remote image ([9fa49f9](https://github.com/baselithcore/baselithcore/commit/9fa49f9bee720f6a13ad10faf69fcb3009b8ce1e))
* **db:** transaction-scoped RLS tenant binding for transaction poolers ([07cee3e](https://github.com/baselithcore/baselithcore/commit/07cee3ee6e98ae20ae0ce2b1b42c2b2a5c756920))
* **helm:** a Qdrant of the release's own — chart 0.10.0 ([dacdb4e](https://github.com/baselithcore/baselithcore/commit/dacdb4e4fb276780ce9b536599be258dcc3379d4))
* **helm:** snapshot the release's Qdrant in the nightly backup — chart 0.10.1 ([fa08b55](https://github.com/baselithcore/baselithcore/commit/fa08b553aa7974e15767bc466333d46f7db9beef))
* **inference:** call the customer's own GPUs directly — OpenAI, Cohere, NIM, mTLS ([3f70600](https://github.com/baselithcore/baselithcore/commit/3f7060040a6b45312665d417d922f9673281a785))
* **plugins:** run setup_app_middleware late when a plugin is enabled ([564930b](https://github.com/baselithcore/baselithcore/commit/564930b93615ec72f1178e0fea2d6379016ed654))
* real-database CI, a wheel smoke that resolves like a user, and a first run that works ([efc542e](https://github.com/baselithcore/baselithcore/commit/efc542ea882ad8afb34bdab66e23afe971be7c34))


### Performance Improvements

* **image:** keep one copy of the model weights; production checklist for isolation and audit ([cc66695](https://github.com/baselithcore/baselithcore/commit/cc66695ae90961d5f924caa039a084173733ffbe))

# [0.41.0](https://github.com/baselithcore/baselithcore/compare/v0.40.2...v0.41.0) (2026-10-01)


### Bug Fixes

* **chart:** the plugin-schema Job reads the release's plugin set ([b103aa4](https://github.com/baselithcore/baselithcore/commit/b103aa4a89d21694285353a82bd109151625603a))
* **ci:** stub torch in the import-isolation control; register pip's vendored urllib3 ([e1c3d28](https://github.com/baselithcore/baselithcore/commit/e1c3d28dafc75af19241231d67d29ec22f4b3a61))
* **observability:** serialize audit chain appends across processes ([9bb6e21](https://github.com/baselithcore/baselithcore/commit/9bb6e2138903081775831753d2fd4151798248a9))
* **plugin_updates:** custom upgrade instructions on a host allow one-click plugin updates ([83bf851](https://github.com/baselithcore/baselithcore/commit/83bf85151845e22ff22981589b3d2e6e210dfc47))
* **plugin-updates:** keep known security state when advisories endpoint ([5a1e44e](https://github.com/baselithcore/baselithcore/commit/5a1e44ea928e6e3d3f37eab714cb8830bf435831))
* **plugin-updates:** treat 404 from advisories endpoint as no advisories ([bf4f627](https://github.com/baselithcore/baselithcore/commit/bf4f6279d0f0976a013576210b6f96c86b465ca4))
* **security:** 0600 lock files, bump pyjwt and urllib3; regenerate OpenAPI ([73d6285](https://github.com/baselithcore/baselithcore/commit/73d62850ffa8d5314be05d1779620dff91ca471a))


### Features

* **chart:** database.pluginSchemaInit.extraEnv, env for the schema Job only ([5e9c599](https://github.com/baselithcore/baselithcore/commit/5e9c599b812f54d8ed6fdec6439360d8973e33be))
* **core:** add connectors contract with SSRF-guarded HTTP, credentials, ([dd46e60](https://github.com/baselithcore/baselithcore/commit/dd46e60cd257a364377abe1f6d73442ca941fa4b))
* **core:** billed-usage sink for spend ledgers, drain signal for long-lived streams ([4d7f8dc](https://github.com/baselithcore/baselithcore/commit/4d7f8dca75855fe6fd08734f71283cc7d92776e1))
* **db:** core.db.rls_policy - core's tenant_isolation policy for plugin tables ([c389d98](https://github.com/baselithcore/baselithcore/commit/c389d986c5a7dad413a780fa7e6d0b9872d4d164))
* **deploy:** serve a self-contained 5xx page from the edge gateway ([f9d2ba7](https://github.com/baselithcore/baselithcore/commit/f9d2ba7cb21525d49a6f76fa628cc795f62f4ca0))
* **helm:** inference endpoints and optional TEI model servers — chart 0.9.0 ([2ae8418](https://github.com/baselithcore/baselithcore/commit/2ae8418cf80e7ea305c855611cccf68357829d43))
* **inference:** out-of-process inference services with an in-process ML guard ([1d0037e](https://github.com/baselithcore/baselithcore/commit/1d0037ef4af7c2c56a78ed283df391f24d8dbab1))
* **metrics:** scrape-only credential for /metrics, backup failure alert ([85a4016](https://github.com/baselithcore/baselithcore/commit/85a4016da96aca424f1363f8906778569afde566))
* **plugin_updates:** one-click plugin updates for host installs ([21a1db1](https://github.com/baselithcore/baselithcore/commit/21a1db1297ebfb4a40148ed76ae1a2ff202d2169))
* **plugin-updates:** add provenance trust mode and upgrade instructions ([af018c0](https://github.com/baselithcore/baselithcore/commit/af018c083cfa679c3b029fd69ec9cfefe4723789))
* **plugin-updates:** add signed per-file release manifest ([c1ee2e9](https://github.com/baselithcore/baselithcore/commit/c1ee2e98aea605d1d4e701b8becb23df1c668115))
* **plugin-updates:** add signed plugin update checker with overlay load ([c485547](https://github.com/baselithcore/baselithcore/commit/c48554712ddb0b095aa85ec0b4107e8de9989f8b))
* **plugin-updates:** reference public core release via CORE_VERSION and ([c947af1](https://github.com/baselithcore/baselithcore/commit/c947af121197f1d9034ebebfb1a298d22bb57a0a))
* **rls:** plugin activation runs as the system tenant; chart for pre-made roles ([c67f637](https://github.com/baselithcore/baselithcore/commit/c67f637097992398cc79612a05a5fbf8f9a5ea3f))


# [0.40.2](https://github.com/baselithcore/baselithcore/compare/v0.40.1...v0.40.2) (2026-09-29)


### Bug Fixes

* **world_model:** StatePredictor no longer needs an LLM to be constructed ([eea702a](https://github.com/baselithcore/baselithcore/commit/eea702a9da3bdfa72ad12c6ed7b6b1f9136ea690))


# [0.40.1](https://github.com/baselithcore/baselithcore/compare/v0.40.0...v0.40.1) (2026-09-29)


### Bug Fixes

* **privacy:** an erasure a provider could not perform is reported failed, never as zero records ([cb561f5](https://github.com/baselithcore/baselithcore/commit/cb561f5af8293ccbbb192913178e6812cef08817))

# [0.40.0](https://github.com/baselithcore/baselithcore/compare/v0.39.0...v0.40.0) (2026-09-26)


### Bug Fixes

* **core:** prune excluded trees when hashing a plugin; expire stale DLQ records on read ([a20e850](https://github.com/baselithcore/baselithcore/commit/a20e850e95f56bc40e8b8d5b0192eee4e4178c68))
* **core:** wire and repair what the core audit found unreachable or broken ([8b2fa60](https://github.com/baselithcore/baselithcore/commit/8b2fa60d399f9a47aabe1a6bc64bcecfe9e22ac9))


### Features

* **config:** exempt plugin-owned env vars from typo detection ([52d996d](https://github.com/baselithcore/baselithcore/commit/52d996d92f5091de50d1034463c4d43916d60efb))
* **core:** LLM rate limit, guardrail normalisation, path-independent resume, summarised compaction ([36bb400](https://github.com/baselithcore/baselithcore/commit/36bb4003cc232673418ca5d699aca7638861ba95))
* **core:** harden auth, quota, LLM, and DB layers ([9825eff](https://github.com/baselithcore/baselithcore/commit/9825efffeb4cb22fe0f35a9a2dd4eedc62c3751e))
* **llm:** add vLLM provider with dedicated config, preflight, and fallback ([6e38bfa](https://github.com/baselithcore/baselithcore/commit/6e38bfa6ee39737851678f9a5f71387905c6b894))
* **llm:** filter thinking-model reasoning from vLLM provider output ([b4e6fe0](https://github.com/baselithcore/baselithcore/commit/b4e6fe0dd9892d2644ebee6a46759716e182824d))
* **llm:** re-resolve pin per call on funnel-issued services ([e6d8fb6](https://github.com/baselithcore/baselithcore/commit/e6d8fb6da11f77eac21173ca1e460a8a80664d23))
* **llm:** route vLLM calls across several servers by model via LLM_VLLM_ENDPOINTS ([08ae3e7](https://github.com/baselithcore/baselithcore/commit/08ae3e7724072137c90f83c7ec828fa5f0a4eecc))
* **llm:** route vLLM through governed clients and console-stored credentials ([f17e56f](https://github.com/baselithcore/baselithcore/commit/f17e56f36dcb7d191d68d33113fa9ed9e02cc3ea))
* **security:** harden auth, quota, idempotency and cache layers ([4a79e72](https://github.com/baselithcore/baselithcore/commit/4a79e7236ee0ab5a67a9adf0e79725bb061bf911))

# [0.39.0](https://github.com/baselithcore/baselithcore/compare/v0.38.2...v0.39.0) (2026-09-23)


### Bug Fixes

* **cli:** count real plugins not gitignored residue in info/doctor ([e2e95bc](https://github.com/baselithcore/baselithcore/commit/e2e95bccbad1a3f5d3a24b5820a1de201fa8ca6f))
* **core:** stop the output guard, eval metrics, scaffold and search cache misleading ([2ba1f07](https://github.com/baselithcore/baselithcore/commit/2ba1f0712b060fc1ccf24b1103f242005285f549))
* **tests:** stop a CLI test rewriting the tracked plugins.yaml ([1cfe3f4](https://github.com/baselithcore/baselithcore/commit/1cfe3f4279661591705fcbce86bc8debd5c062b4))


### Features

* **core:** put streaming under the loop's controls, durable webhooks, env guardrails ([c26948e](https://github.com/baselithcore/baselithcore/commit/c26948ef6021f8a21e35f30e6050429a418955b5))
* **core:** wire what core declared but never ran ([6962f33](https://github.com/baselithcore/baselithcore/commit/6962f3339885a48d78b0dcfa3bb774856db2d834))
* **plugins:** optional manifest display_name for consoles and the catalog ([17d27da](https://github.com/baselithcore/baselithcore/commit/17d27da29233223a514af7db12868de97f68f7b1))

## [0.37.1](https://github.com/baselithcore/baselithcore/compare/v0.37.0...v0.37.1) (2026-09-21)


### Bug Fixes

* **image:** pin what the builds still fetched by name ([f24350f](https://github.com/baselithcore/baselithcore/commit/f24350f2ea53c2db708a2eb80c2df77ba5430dea))
* **sandbox:** pin the libraries the sandbox image installs ([4f27d6c](https://github.com/baselithcore/baselithcore/commit/4f27d6c7414ec07a2fa62bfb115f942c946e2417))

# [0.37.0](https://github.com/baselithcore/baselithcore/compare/v0.36.0...v0.37.0) (2026-09-21)


### Bug Fixes

* **core:** let spans nest across tracers, not only within one ([8124508](https://github.com/baselithcore/baselithcore/commit/8124508f11665718a8fd35d90ee75d6e3907d6e1))
* **core:** satisfy list invariance at the reranker's predict call ([ca30830](https://github.com/baselithcore/baselithcore/commit/ca30830d585420882cc4246bc9308baf7adae7d4))
* **core:** stop a model one feature needs from refusing the whole boot ([60b8f87](https://github.com/baselithcore/baselithcore/commit/60b8f8787a5e1ac9f650d69633be159563f65cf4))
* **docs-mcp:** unblock the documentation server and repair its search ([3e4dad2](https://github.com/baselithcore/baselithcore/commit/3e4dad229828c6be34f77ad91b916523c0b35d8c))
* **examples:** repair the reference agent and lint every example ([13b23ae](https://github.com/baselithcore/baselithcore/commit/13b23ae760dcdef7aa544cdc66c25945114caf67))


### Features

* **core:** add the baselith public facade and API stability tiers ([85a9bde](https://github.com/baselithcore/baselithcore/commit/85a9bdec2de0ce1e8cbe9f8c158be3a318319f03))
* **core:** let an upload route raise its own body-size cap ([6aafc35](https://github.com/baselithcore/baselithcore/commit/6aafc35612013791a70c9269d546ae49b6b3740c))


### Performance Improvements

* **core:** resolve package exports and provider SDKs lazily ([21b13fb](https://github.com/baselithcore/baselithcore/commit/21b13fba9b11d99cec486b5eec11269344e42dc5))
* **docs-mcp:** serve documentation by section instead of by page ([02540e8](https://github.com/baselithcore/baselithcore/commit/02540e883b2571ed00d9e556c503e063df5bcc29))

# [0.36.0](https://github.com/baselithcore/baselithcore/compare/v0.35.1...v0.36.0) (2026-09-19)


### Bug Fixes

* **cli:** let a failed marketplace command fail ([8472256](https://github.com/baselithcore/baselithcore/commit/8472256abaa3338b84aed846512f8134272d72fc))
* **cli:** let the CLI own its logging, and re-record the demos it exposed ([3ff8699](https://github.com/baselithcore/baselithcore/commit/3ff86996a52b391977a00be9a18e45eb11c73029))
* **core:** make the synchronous chat stream actually synchronous ([a19486a](https://github.com/baselithcore/baselithcore/commit/a19486a8ccff9d37adc032da41d320d7f18e8fba))
* **graph:** give the synchronous query surface a synchronous cache ([20bfc0b](https://github.com/baselithcore/baselithcore/commit/20bfc0bd538158067b942fd05512571ca59faea3))


### Features

* **core:** export logs over OTLP, select the wire protocol, modernise packaging ([19ed13e](https://github.com/baselithcore/baselithcore/commit/19ed13ee7a2cc4e9520609dbcee2979de4989e1c))
* **core:** let a deployment name the landing its root redirects to ([9ecf32e](https://github.com/baselithcore/baselithcore/commit/9ecf32eccfa62290d396683c4fa554cdb24cf1c3))
* **core:** make LLM failover explicit, accountable and checked at startup ([4586a27](https://github.com/baselithcore/baselithcore/commit/4586a27063dbecb686d78cabf187d69885e7f05d))


### Performance Improvements

* **core,deploy:** one Redis round trip per idempotent request, and knobs an operator can see ([400f204](https://github.com/baselithcore/baselithcore/commit/400f20417288428f77379f979244471102cd5f1f))

## [0.35.1](https://github.com/baselithcore/baselithcore/compare/v0.35.0...v0.35.1) (2026-09-18)


### Bug Fixes

* **cli:** a missing data directory must not hold the server down ([758fb91](https://github.com/baselithcore/baselithcore/commit/758fb916a25f45eedfc72c25770c6b804ca5d0bb))
* **plugins:** read the frontend and entry_point contracts the way manifests actually write them ([1693b6f](https://github.com/baselithcore/baselithcore/commit/1693b6f6452abc57c6e701fea7125c0b804aebc7))
* **realtime:** stop Redis pubsub from dying after idle silence and leaking pool connections ([fa01b89](https://github.com/baselithcore/baselithcore/commit/fa01b89e72e6d42f3db18d878870cbe5db226c8e))

# [0.35.0](https://github.com/baselithcore/baselithcore/compare/v0.34.0...v0.35.0) (2026-09-16)


### Bug Fixes

* **ci:** restore the three gates the branch left red ([d10af43](https://github.com/baselithcore/baselithcore/commit/d10af4316c87b5cfa6d6fe2a2c48a3879f93625f))
* **cli:** unwedge the gates and make generated env files owner-only ([8cfd0b2](https://github.com/baselithcore/baselithcore/commit/8cfd0b276aa4cfb0fbaf60b1548ee88da9b43cbf))
* **docker:** align core integration runtime ([1178d15](https://github.com/baselithcore/baselithcore/commit/1178d15c8dac46142b65c4a46f45de658c2d1cf6))
* **docker:** stabilize clean plugin installs ([03877e1](https://github.com/baselithcore/baselithcore/commit/03877e1c4b643a89de33f265f87740ce95c61fd7))
* **plugin:** align router scaffold health path ([24a9b06](https://github.com/baselithcore/baselithcore/commit/24a9b064b2ea1eed744c5106c8302ca43a986960))
* **plugin:** honor docker http port during health checks ([3288286](https://github.com/baselithcore/baselithcore/commit/32882865805d10c7d5f01a6ffdeccf10750bb570))
* **run:** make service preflight fail open by default ([80bec40](https://github.com/baselithcore/baselithcore/commit/80bec40ae15916e560f621056d6ccdf2dfd466fa))
* **scripts:** rename the installation runner out of the gate namespace ([35717a1](https://github.com/baselithcore/baselithcore/commit/35717a11388e2a1e03683bff6dd31b583fca30c4))
* **security:** declare the second phantom-setuptools advisory ([211b3c3](https://github.com/baselithcore/baselithcore/commit/211b3c341bdf76fd156d733329e58692432f1b3a))
* **setup:** propagate secret key to docker core env ([9eab364](https://github.com/baselithcore/baselithcore/commit/9eab364e648f4ba7ff3dd2a5a378fb4a2dc439e9))


### Features

* **docker:** add standalone runtime startup ([3aff6d7](https://github.com/baselithcore/baselithcore/commit/3aff6d77f91ba1c05cf459189086e882b2c3c4ce))
* **plugin:** add docker sync command ([dafdee1](https://github.com/baselithcore/baselithcore/commit/dafdee176d8a107bf20b7c86cbd8239389283acf))
* **plugin:** consolidate docker install workflow ([82956f1](https://github.com/baselithcore/baselithcore/commit/82956f1377adc9e3b92eaae01f0c37128bf65c0e))
* **plugin:** standardize docker plugin workflow ([9bc32cf](https://github.com/baselithcore/baselithcore/commit/9bc32cf8009f126abd503a4c8d7fd2c50f531b2c))

# [0.34.0](https://github.com/baselithcore/baselithcore/compare/v0.33.1...v0.34.0) (2026-09-16)


### Bug Fixes

* **ci:** keep the auto-fix hooks out of vite's committed bundles ([3e8cf76](https://github.com/baselithcore/baselithcore/commit/3e8cf76e449b6429f1655825d69d87f9702637a0))
* **security:** declare pip's vendored msgpack and its phantom setuptools ([c4787f1](https://github.com/baselithcore/baselithcore/commit/c4787f10694285f5a38d39969bb2865a5c74375c))


### Features

* **plugins:** schema is deploy work, so the app never needs DDL ([b45de76](https://github.com/baselithcore/baselithcore/commit/b45de76e77555a0caae573587688ea04dad7f64d))

## [0.33.1](https://github.com/baselithcore/baselithcore/compare/v0.33.0...v0.33.1) (2026-09-15)


### Bug Fixes

* **ci:** grant the image workflow the scope its SARIF upload needs ([0c21b19](https://github.com/baselithcore/baselithcore/commit/0c21b1942a6693d06757ca92e77218ce9f883e6a))
* **docker,ci:** drop 880MB the image cannot run, gate CVEs before the tag exists ([f63c2d5](https://github.com/baselithcore/baselithcore/commit/f63c2d5fb0ef7038715a7c6a1dcc83d15c07e8d4))
* **docs-sync:** stop prose about the opt-out from switching the gate off ([83c23a6](https://github.com/baselithcore/baselithcore/commit/83c23a6aa926329eead9d7b80ac17f9cfd7f58ce))
* **security,observability:** make RLS actually apply, attribute LLM spans to their plugin ([42aa14a](https://github.com/baselithcore/baselithcore/commit/42aa14a464b425f98c64889d46dee1637878b6ea))

# [0.33.0](https://github.com/baselithcore/baselithcore/compare/v0.32.0...v0.33.0) (2026-09-14)


### Bug Fixes

* **a2a,tests:** stop dropping the final SSE event, isolate the CLI dispatch map ([23c459c](https://github.com/baselithcore/baselithcore/commit/23c459c561db2492d3c12f62ae1de92cd0420730))
* **baselithbot:** stop leaking the dashboard token into URLs, and unblock the UI under CSP ([dffd63f](https://github.com/baselithcore/baselithcore/commit/dffd63f411d712a9f11e130f5356e73401c7ce39))
* **chart:** stop shipping a stale image tag, keep streams alive, validate the chart ([6f54329](https://github.com/baselithcore/baselithcore/commit/6f54329b0d61f345f019147dceba8a558b4c6047))
* **compose:** four files instead of six, and a production stack with a vector store ([60173df](https://github.com/baselithcore/baselithcore/commit/60173df7e00dc9b9d47cc8210faad9ff19441d28))
* **config,tests:** honour ObservabilityConfig kwargs, drop an SSE ordering assumption ([c50f33c](https://github.com/baselithcore/baselithcore/commit/c50f33c11a4511e4677ff9d3f15a621808acecd3))
* **core,chart:** honour the plugin enable-list in create_app, persist embedded Qdrant by path, ship plugins.yaml from the chart ([6215669](https://github.com/baselithcore/baselithcore/commit/62156691f09bedcf8294e82bb08e12c424b57897))
* **core:** resolve no-any-return mypy errors in version.py and _auth_memo.py ([14cf85e](https://github.com/baselithcore/baselithcore/commit/14cf85e37c2fe0a26ee587b94dc84a3b0c012f9e))
* **docker:** apply Debian security updates on top of the pinned base ([b6f82b1](https://github.com/baselithcore/baselithcore/commit/b6f82b1ced9a56d2d094e9e662a4329a3731af6e))
* **docker:** one Dockerfile, with the CLI and the thread caps it was missing ([7c6bc35](https://github.com/baselithcore/baselithcore/commit/7c6bc355d229918e7e17511249c40f0f3bdec94e))
* **docker:** run the security upgrade last, so it happens more than once ([afadc89](https://github.com/baselithcore/baselithcore/commit/afadc89a34fbf9e8601b0b3d4d19e8e75301e6c9))
* **mcp,a2a:** bring both protocol surfaces up to their declared versions ([4737ebf](https://github.com/baselithcore/baselithcore/commit/4737ebf4aa0234136df377d106b59afce182433f))
* **plugins:** keep Cargo's build directory out of the signed surface ([c3f1b85](https://github.com/baselithcore/baselithcore/commit/c3f1b85aff3335faccde865b67c5efef72044c69))
* **security:** make the Semgrep suppressions in core/nlp/models.py effective ([eda412a](https://github.com/baselithcore/baselithcore/commit/eda412a2185aaae089a1f2bfed108ab99cfe2376))
* **tenancy:** close two cross-tenant paths and make out-of-request work declare itself ([3fbbea5](https://github.com/baselithcore/baselithcore/commit/3fbbea5b83950e05f6b993af36673bccedff91b5))
* **tests:** mock the API-key denylist Redis client, add CI env for it ([8d80d90](https://github.com/baselithcore/baselithcore/commit/8d80d9068681bcded80f11c80eadfaa092a03684))


### Features

* **agent:** drive the typed agent loop with real message history ([4d82cc8](https://github.com/baselithcore/baselithcore/commit/4d82cc870379f30923babd89b30f41b3aa7812c5))
* **api,sdk:** make the streaming chat endpoint speak SSE, and fix the stack order around it ([4d485aa](https://github.com/baselithcore/baselithcore/commit/4d485aac1852f2e04d80beb89d300fd6645794fb))
* **chart:** offsite backups — copy each dump to an object store, dedicated backup ServiceAccount ([cb5d072](https://github.com/baselithcore/baselithcore/commit/cb5d072ed11d88c1141bde442afb7755ecc0465f))
* **chart:** ship the alert rules that go with the ServiceMonitor ([23fe19a](https://github.com/baselithcore/baselithcore/commit/23fe19a136b61d2953978686b3820bbbd0199d1f))
* **llm:** modernise the provider layer for the current Anthropic API ([1a83306](https://github.com/baselithcore/baselithcore/commit/1a833066b46e58db497e66959ea314fd90f2a49b))
* **llm:** report token usage measured outside the LLM funnel ([8bb574a](https://github.com/baselithcore/baselithcore/commit/8bb574aefa54129c70617f68d7ede74368116f5e))
* **observability:** correlate background work, and stop the config from refusing to load ([31897c2](https://github.com/baselithcore/baselithcore/commit/31897c2eae3dbb9f358de0c2454e4a3adfd1815c))
* **orchestration:** make the agentic safety machinery actually run ([97e77c8](https://github.com/baselithcore/baselithcore/commit/97e77c83494b0530b4a31a2b8e15d3d75e72d550))
* **plugins,orchestration:** make the registered agents readable without an orchestrator ([c74ba1f](https://github.com/baselithcore/baselithcore/commit/c74ba1fd3fde7748f6e57da1e3e8ec7802f669d4))
* **plugins:** sign the manifest, validate it strictly, and give vendors a namespace ([ce05817](https://github.com/baselithcore/baselithcore/commit/ce05817f025e1f05dc8e12dce18302224bb51c53))


### Performance Improvements

* **nginx:** let the health and metrics locations use the upstream keepalive pool ([169c59f](https://github.com/baselithcore/baselithcore/commit/169c59f06468c669d85dc774cebb215c7b0b908a))

# [0.32.0](https://github.com/baselithcore/baselithcore/compare/v0.31.1...v0.32.0) (2026-09-09)


### Bug Fixes

* add explicit type casts to nullable Postgres query placeholders to resolve data type ambiguity errors ([9a72db7](https://github.com/baselithcore/baselithcore/commit/9a72db7cf3be9b8fb2658b422e55dfbb5f622ee7))
* **ci:** restamp the OpenAPI specs after the 0.31.1 release ([c6511d4](https://github.com/baselithcore/baselithcore/commit/c6511d492ffb16e9c40fbf7cdf9ae22767fe53ec))


### Features

* add seedFromImage support to initialize writable volumes from image paths in initContainers ([998cf5e](https://github.com/baselithcore/baselithcore/commit/998cf5ec2dcddcb26296c8ed570ad83438bdb4b4))
* automate pip-audit ignore list via central .trivyignore.yaml registry and expiry-aware script ([a9ffa9b](https://github.com/baselithcore/baselithcore/commit/a9ffa9b97ea7facd064cd9275fa58d07b39034d6))
* implement environment variable alias scoping for configuration classes and add a pre-commit check to verify config consistency with documentation. ([9ee427c](https://github.com/baselithcore/baselithcore/commit/9ee427c050da9eeabc4472a0feb8bbf4ab4536f4))
* support KEDA autoscaling, improve doctor CLI environment checks, and fix plugin dependency ordering ([ea82ce8](https://github.com/baselithcore/baselithcore/commit/ea82ce8bc24c6a25425363a9631cf73250352272))

## [0.31.1](https://github.com/baselithcore/baselithcore/compare/v0.31.0...v0.31.1) (2026-09-06)


### Bug Fixes

* **image:** refresh the base digest and take setuptools from PyPI ([de9058f](https://github.com/baselithcore/baselithcore/commit/de9058fd3de60b80abf2f4f17f8a8329a43ed0fb))

# [0.31.0](https://github.com/baselithcore/baselithcore/compare/v0.30.0...v0.31.0) (2026-09-06)


### Bug Fixes

* **ci:** regenerate OpenAPI specs, triage the red-team PAT fixture, document the security guards ([b5740b3](https://github.com/baselithcore/baselithcore/commit/b5740b34f31e51640f225dd1b803b586e2f9e887)), closes [#69](https://github.com/baselithcore/baselithcore/issues/69)
* **deploy:** make the Helm chart installable and stop Alembic discarding migrations ([0421857](https://github.com/baselithcore/baselithcore/commit/0421857256f0c4e1f613c9a18dba18fc4c66c56c))
* **helm:** derive ALLOW_ORIGINS from the ingress hosts ([f99b057](https://github.com/baselithcore/baselithcore/commit/f99b0574547dd0df0fad925989c6cdde826360f9))


### Features

* bump version to 0.31.0 and integrate container image publishing into the CI pipeline ([cdfffbf](https://github.com/baselithcore/baselithcore/commit/cdfffbf9a98e34b67d785913186fbed4fc726493))
* implement automated performance budget validation with custom assertion scripts and unit tests ([b8b4634](https://github.com/baselithcore/baselithcore/commit/b8b4634334e6cbb6a9228e1f0a394b8284898899))
* implement baselithbot dashboard UI, add extensive documentation, and enhance backend replay and tenancy controls. ([2612863](https://github.com/baselithcore/baselithcore/commit/26128631f1e8ab1e712d0d37a4be560040f5c9ae))
* implement COOP/CORP security headers, fix X-Forwarded-For trusted proxy configuration, add Dependabot, and improve observability tests. ([2060603](https://github.com/baselithcore/baselithcore/commit/20606038647ef09735458dbfd64d44c10f2959cb))
* implement durable tool-call idempotency, workflow versioning, and unified event streaming infrastructure ([37e84f3](https://github.com/baselithcore/baselithcore/commit/37e84f3b58c6762fccec53dfec0a568f7c161b70))
* implement row-level security and tenant isolation with database schema updates and documentation cleanup ([aff4a16](https://github.com/baselithcore/baselithcore/commit/aff4a16f9e6b352987c1e25dfe65bb5b776d8613))

# [0.30.0](https://github.com/baselithcore/baselithcore/compare/v0.29.0...v0.30.0) (2026-09-05)


### Features

* add automated documentation consistency validation framework and CI workflow integration ([73d2acb](https://github.com/baselithcore/baselithcore/commit/73d2acb03967def964dc9bb68d888b682a7bffa3))
* close docs-vs-code gaps the consistency gate surfaced ([697af9b](https://github.com/baselithcore/baselithcore/commit/697af9b9e27418456181f1f6f2539efb2d76bcec))
* enable query-aware context assembly and implement token allocation tracking in LoopBudget ([46d1f93](https://github.com/baselithcore/baselithcore/commit/46d1f931f0c881c29c2fc77bde008e895728ff8f))
* implement query-gated context selection using BM25, add text canonicalization, and refine search thresholding. ([67eec6a](https://github.com/baselithcore/baselithcore/commit/67eec6aa26752a56468f203a88406624cbae0abf))

# [0.29.0](https://github.com/baselithcore/baselithcore/compare/v0.28.0...v0.29.0) (2026-09-04)


### Bug Fixes

* add AliasChoices to config models for consistent environment variable resolution and update CI to use locked dependencies via uv export ([2b6c208](https://github.com/baselithcore/baselithcore/commit/2b6c2080401d1bbc13ca02794b3fe25610c40a72))


### Features

* add BaselithCore Plugin Exception to allow permissive and proprietary plugin licensing ([c90b8a6](https://github.com/baselithcore/baselithcore/commit/c90b8a634a1a83541cae95c81116014f46bac54c))
* enforce production startup failure for unvalidated hosts and dynamic rate-limiter fail-mode resolution ([28c2ad5](https://github.com/baselithcore/baselithcore/commit/28c2ad57cf8f10022a78772f5a6610d24394493a))
* implement new modular CSS architecture and styling system for MkDocs site ([e85159e](https://github.com/baselithcore/baselithcore/commit/e85159e9f6dd358a29e3335b5ea854227791a5dd))
* implement shared, bounded connection pooling for synchronous Redis clients and add documentation for Kubernetes deployment security and liveness probes. ([6c4095c](https://github.com/baselithcore/baselithcore/commit/6c4095cfec57ae1427bfb8fd3ff82d3239aab877))

# [0.28.0](https://github.com/baselithcore/baselithcore/compare/v0.27.0...v0.28.0) (2026-08-30)


### Bug Fixes

* **a2a:** stop a malformed peer-secret entry from reaching the log ([fc16800](https://github.com/baselithcore/baselithcore/commit/fc1680084ffd7f91cc52b5e41521ee11fcdbad2c))
* **auth:** stop a malformed JWT_KEYS entry from logging key material ([ab915c0](https://github.com/baselithcore/baselithcore/commit/ab915c0d063952d989d641e665f338b9f4bb916e))
* clear the remaining Bandit and Semgrep findings at the source ([747d426](https://github.com/baselithcore/baselithcore/commit/747d426c948cd567ec13655676c7d4ae95722347))


### Features

* add LLM-as-judge evaluation framework, ColonyNodeAdapter, and Redis-backed run event streaming bridge. ([abb07db](https://github.com/baselithcore/baselithcore/commit/abb07dbb29ad5161b84873d423cc0a9ccc25cd0d))
* add register_workflow for first-class graph registration and implement fail-closed behavior for LOOP nodes ([8ed3855](https://github.com/baselithcore/baselithcore/commit/8ed3855c882aba17e95c09655d06a4859fe29065))
* add support for peer-specific secrets and identity binding in A2A security layer ([5d42ac2](https://github.com/baselithcore/baselithcore/commit/5d42ac28f7a34a3caba63f2127bf0805b92237d8))
* complete agentic production-readiness program — enforcement hook bus, engineered-loop productionization, governed self-modification, scheduled workflows, async agent runs, AP2 payment execution, evolutionary search, and realtime duplex voice ([5a7f304](https://github.com/baselithcore/baselithcore/commit/5a7f30479d1d6eb14b5b87441b7f43a06f5dec68))
* enable durable checkpointing by default, introduce bounded in-memory store, and implement streaming RAG with guarded output via `StreamGuard` ([cd1c8d1](https://github.com/baselithcore/baselithcore/commit/cd1c8d138a0dbc005d95c5fee8b247c32c33a0a2))
* enhance orchestration with tool hooks, rate limiting, SQLite checkpointing, flow handlers, and evaluation baselines. ([8f38891](https://github.com/baselithcore/baselithcore/commit/8f38891b6c6048681249fcbd4bd7aabe08504ab4))
* implement catalog-based prompt management, content moderation guardrails, and durable workflow execution with checkpointing. ([600347e](https://github.com/baselithcore/baselithcore/commit/600347e14f74bae4de7c140691ff3477e854247b))
* implement hierarchical orchestration, autonomous skill distillation, and task scheduling with expanded guardrails and test coverage. ([4a8f199](https://github.com/baselithcore/baselithcore/commit/4a8f19977276e5de6a00188176f281de8d171513))
* implement skill evolution system for automated agent knowledge and skill generation ([4cdb9b2](https://github.com/baselithcore/baselithcore/commit/4cdb9b2cf0653df2de1935c660484d1f1e694204))
* implement WebSocket chat, durable prompt synchronization, Anthropic cloud-native backends, and Presidio-based PII redaction. ([2d10079](https://github.com/baselithcore/baselithcore/commit/2d1007958a93a30bff8040841766c8f6170ec66a))
* introduce HUMAN approval-gate node, Crew-in-graph adapter, and opt-in output moderation for streaming and non-streaming responses. ([fa18341](https://github.com/baselithcore/baselithcore/commit/fa183418e099316000bf5ee00ec78ca14fe9d8fe))


### Performance Improvements

* optimize Redis scratchpad operations, add LLM concurrency limits, and include vector store health status ([c633b52](https://github.com/baselithcore/baselithcore/commit/c633b52fa67b4fd0dc1271e07a28e985af1af490))

# [0.27.0](https://github.com/baselithcore/baselithcore/compare/v0.26.0...v0.27.0) (2026-08-28)


### Bug Fixes

* **llm:** fail over to the fallback chain on the streaming path too ([0849167](https://github.com/baselithcore/baselithcore/commit/0849167a27209eb1cbb4e9c3dcc7688ecb8f7388))
* **llm:** honour a plugin's pinned provider in background jobs too ([316204e](https://github.com/baselithcore/baselithcore/commit/316204e22a88b14b35f7a01c637e827e457aba15))
* secure operator console API key handling by making input write-only and excluding CodeQL scan finding ([bd7b3ca](https://github.com/baselithcore/baselithcore/commit/bd7b3cacdd34d5012a6d636b3ecf9e6bdc23b86e))


### Features

* apply task queue config defaults to scheduled jobs and add regression tests ([fc4e5a5](https://github.com/baselithcore/baselithcore/commit/fc4e5a5a36cc08bd21a82eb11386dbdf2a005ce2))
* implement MCP HTTP authorization, rate limiting, and core security hardening with updated dependency management. ([0dfbecf](https://github.com/baselithcore/baselithcore/commit/0dfbecfca88ffeafc4ebe6d413a554499a2c27c0))
* implement non-blocking logging via QueueHandler, redact DSN credentials in serialization, and add replay protection and startup host checks. ([ce9be65](https://github.com/baselithcore/baselithcore/commit/ce9be657a457d7e3214283b0f1f3dc2091c91b01))
* implement plugin-specific environment variable namespacing with a primary allowlist gate and deprecation-ready legacy opt-out. ([ff1bbca](https://github.com/baselithcore/baselithcore/commit/ff1bbcafd39395c923c3baa04baf2fa7102351b9))
* implement pre-retrieval RAG answer cache with version-aware invalidation and add network aliasing for Redis compatibility ([5413731](https://github.com/baselithcore/baselithcore/commit/5413731c45e57e36ea49d4b927dccf63a54cbfff))
* implement security and concurrency guardrails by moving tool validation outside semaphore limits and adding X-API-Key support to quota middleware. ([bebf4a6](https://github.com/baselithcore/baselithcore/commit/bebf4a65065ce1daa0495ed9c40803c8870dc272))
* introduce dedicated Ollama endpoint configuration and per-stage fallback timeouts to prevent configuration leaks and request hangs. ([ce99d7b](https://github.com/baselithcore/baselithcore/commit/ce99d7b66021b09eb1c45728750a18d2cf2f5959))

# [0.26.0](https://github.com/baselithcore/baselithcore/compare/v0.25.0...v0.26.0) (2026-08-21)


### Bug Fixes

* **config:** OTLP example endpoint 4317 to match gRPC exporter ([9edc41b](https://github.com/baselithcore/baselithcore/commit/9edc41b51b4cedaa44c03d7149642c4dd313dce6))
* **deploy:** wire scrape credentials and multiprocess metrics dir ([13a8aab](https://github.com/baselithcore/baselithcore/commit/13a8aabf6abbd17ed5389e239518e00cb559cd91))
* **observability:** declare /metrics HTTPBasic security in the OpenAPI spec ([3af2668](https://github.com/baselithcore/baselithcore/commit/3af2668d603e5223efd35bbf81acc405b981b4e7))
* **observability:** multiprocess-aware /metrics with configurable auth ([e9f32de](https://github.com/baselithcore/baselithcore/commit/e9f32def7d6627d621fd78ce4565714c62d62d07))
* prevent log injection by explicitly replacing newline characters in logsafe utility ([19f0490](https://github.com/baselithcore/baselithcore/commit/19f04908cad91767fa98fb3786b14ff44ec1efa0))


### Features

* add startup warning for short API keys to ensure security of SHA-256 lookups ([918c40b](https://github.com/baselithcore/baselithcore/commit/918c40b065240b9c99578ee928997bfa7ede4186))
* **auth:** Redis-backed API-key revocation shared across workers ([0cebf7c](https://github.com/baselithcore/baselithcore/commit/0cebf7cee4be7d468e102c0a2a8cc43335f391c0))
* **auth:** reinstate_key clears the persistent revocation tombstone ([e0911b3](https://github.com/baselithcore/baselithcore/commit/e0911b361493fd99b6987725f06e7f8ef459da6b))
* **deploy:** pre-deploy migration Job, startupProbe, multi-stage multi-arch release image ([1d7e6b2](https://github.com/baselithcore/baselithcore/commit/1d7e6b29fba3f32ea7e5dfdf557181ddb9b17c1a))
* **plugins:** declare true autonomy categories on first-party tools ([3170198](https://github.com/baselithcore/baselithcore/commit/3170198b7ce4856fb10180f707dd313446dc17ad))
* **plugins:** Ed25519 publisher signatures with deployment trust roots ([221a98e](https://github.com/baselithcore/baselithcore/commit/221a98ee5afa2ce69938a2a85461b0bd003a4879))
* **quality:** branch-coverage gate 75, PBT, OpenAPI conformance, Python matrix, release attestations ([5e355ad](https://github.com/baselithcore/baselithcore/commit/5e355ad1551cf7b4b508e04fa3832f68428599f7))
* **security:** RATE_LIMIT_FAIL_MODE=closed rejects on Redis outage ([c446dc9](https://github.com/baselithcore/baselithcore/commit/c446dc9a4b3e4f22d8f22515cb1c49a24c9a434e))

# [0.25.0](https://github.com/baselithcore/baselithcore/compare/v0.24.0...v0.25.0) (2026-08-20)


### Features

* add blob: to img-src CSP directives to support client-side object URL image rendering ([c6ded98](https://github.com/baselithcore/baselithcore/commit/c6ded98261fc8b9b06682432831ca0328031c8d5))
* **auth:** enforce RFC 8693 delegation semantics end-to-end; scoped retries, RLS binding memo, async health probe ([ce1132d](https://github.com/baselithcore/baselithcore/commit/ce1132dd41179b1a96d785d76a23b4d8a5ae8074))
* implement OAuth 2.1 authorization server protocol layer with PKCE, scope resolution, and request validation. ([e469f5b](https://github.com/baselithcore/baselithcore/commit/e469f5b149528a5ef7ee3f9cead79212cf994d9d))
* implement RFC 8693 OAuth 2.0 Token Exchange protocol logic and validation ([9ab3f53](https://github.com/baselithcore/baselithcore/commit/9ab3f5377f3f67b9b7b8dfa2afea17e971b3656b))
* implement run listing capability in checkpoint stores and add observability span infrastructure ([a4db04b](https://github.com/baselithcore/baselithcore/commit/a4db04bd82d36262556701b031a4657ff1d9cead))
* **security:** harden CSP, JWT kid handling, A2A nonce, plugin env filter, crawler SSRF, compose and CI scanning ([2f4416b](https://github.com/baselithcore/baselithcore/commit/2f4416b86a44d2a9f1c57b23ac7b84d9644dcabc))


### Performance Improvements

* optimize cache invalidation and connection startup latency by implementing token-based index validation, lazy database pool warming, and ndarray-safe serialization. ([3ca7291](https://github.com/baselithcore/baselithcore/commit/3ca729166347cc54deb628982a68c988af72a648))

# [0.24.0](https://github.com/baselithcore/baselithcore/compare/v0.23.0...v0.24.0) (2026-08-18)


### Bug Fixes

* suppress B608 false positives in pgvector SQL queries with nosec annotations ([69d3136](https://github.com/baselithcore/baselithcore/commit/69d31364f696567c6591ebd7b8ce80143c70b00e))


### Features

* add credential caching for PBKDF2 verification, include 'scoped' role in authentication, and update default autonomy for undeclared tools to 'destructive'. ([c251cc6](https://github.com/baselithcore/baselithcore/commit/c251cc698c4e7dea6bcf587defd1d4b998d77d37))
* add pgvector provider implementation and verification tools with lazy loading for optional qdrant dependencies ([f6cc7a5](https://github.com/baselithcore/baselithcore/commit/f6cc7a59ab290f009b87ba067ca63d0f753c9cdf))
* enforce fail-closed security defaults and harden baselithbot dashboard ([33e6508](https://github.com/baselithcore/baselithcore/commit/33e65081ea359fb46b8fce7a03df73b5016813a4))
* implement LLM classification memoization, enforce tenant_id as a reserved JWT claim, and optimize idempotency storage with Redis pipelining. ([540284d](https://github.com/baselithcore/baselithcore/commit/540284d05bf68b115e6337a78cb2e9800f5f9b3c))
* implement Redis socket timeouts, add Anthropic prompt caching, and refine circuit breaker statistics ([d80c19f](https://github.com/baselithcore/baselithcore/commit/d80c19f2109508b08f70419c0f9128043efcf449))
* implement response caching, add Claude-specific token calibration, and optimize LLM judge concurrency for regression tests. ([80f5fc4](https://github.com/baselithcore/baselithcore/commit/80f5fc4b626c9fed7ee7eb5de1a0ec8ef9e0981a))
* implement structured orchestration run events, refactor memory write logic, and introduce Agent Crew and PGVector provider modules. ([ed0514a](https://github.com/baselithcore/baselithcore/commit/ed0514a74b95b209cace68d57b5fb3a724b6da9f))
* introduce robust image validation utility and fix TLS SNI hostname configuration in web scraper. ([22ee1a8](https://github.com/baselithcore/baselithcore/commit/22ee1a8543452761702ac1e622349db35bbe1f40))

# [0.23.0](https://github.com/baselithcore/baselithcore/compare/v0.22.0...v0.23.0) (2026-08-07)


### Features

* add image generation service layer and OpenAI provider implementation ([b4c9b1a](https://github.com/baselithcore/baselithcore/commit/b4c9b1ace36cf21fffbdc4c22ef03ed8df573985))
* add schema adapter to enforce strict JSON requirements for OpenAI structured outputs ([2271bec](https://github.com/baselithcore/baselithcore/commit/2271bece216a27eaf285094ab0248ce3ad34ccfd))
* add stall guard with failure fingerprinting and integrate red-team CI gate ([dde03d0](https://github.com/baselithcore/baselithcore/commit/dde03d064516d2ca945424c1a90312a7a9b614aa))
* add web concurrency tracking to alert plugins about multi-process state limitations ([852c1a1](https://github.com/baselithcore/baselithcore/commit/852c1a13637ee0562813d2403d4fbfafa53f5146))
* implement comprehensive compliance, fairness, and incident reporting frameworks with associated APIs and documentation ([c244207](https://github.com/baselithcore/baselithcore/commit/c244207dc51cfa3aeedbd0585c7bea3e4a8cb490))
* implement JWT key rotation, multi-key support, and per-user token epoch invalidation ([5140e91](https://github.com/baselithcore/baselithcore/commit/5140e91da0ab88bbdc708b738d1eea98b68f1e98))
* run bot as unprivileged user and apply code formatting updates across core modules ([6b43f15](https://github.com/baselithcore/baselithcore/commit/6b43f15744ccb29855b712431d0be16354fe8844))

# [0.22.0](https://github.com/baselithcore/baselithcore/compare/v0.21.0...v0.22.0) (2026-08-03)


### Features

* add stdio transport and support for MCP resource templates, prompts, progress, and argument autocompletion ([6961add](https://github.com/baselithcore/baselithcore/commit/6961add431632646909dbf93d1fe410a1ba2e4bf))
* add support for MCP resource templates, paginated listing, tool output validation, and RFC 9728 protected-resource metadata ([55ecbfb](https://github.com/baselithcore/baselithcore/commit/55ecbfb2b041d229bb2941326d876b7dcc53cb24))
* implement dual-era MCP support with stateless 2026-07-28 discovery and legacy 2024-11-05 fallback. ([5208fe4](https://github.com/baselithcore/baselithcore/commit/5208fe45d92adaede5bd8957a970b0c1c6dcc92e))
* implement MCP stdio transport client and ensure spec-compliant ping and capability handling ([a3cbf3b](https://github.com/baselithcore/baselithcore/commit/a3cbf3bb880694daf0306c06dc0d29117bdc3d22))
* implement MCP tasks extension for long-running detached operations ([934c6a4](https://github.com/baselithcore/baselithcore/commit/934c6a4aca1cbdfc6f73c9f48ff070eed654266b))

# [0.21.0](https://github.com/baselithcore/baselithcore/compare/v0.20.0...v0.21.0) (2026-08-02)


### Bug Fixes

* **baselithbot:** write the VisionConfig singleton to the module that owns it ([c504f1b](https://github.com/baselithcore/baselithcore/commit/c504f1b11d0af979348ab9faec93939021ea50dc))
* **coding-agent:** call the real SandboxService API so code actually executes ([8227748](https://github.com/baselithcore/baselithcore/commit/82277487bbe2413b9749e9fef9d4561bbccac497))
* **gitignore:** anchor the scratch `docs/` rule to the repo root ([0224185](https://github.com/baselithcore/baselithcore/commit/0224185a94dea78f46b769bd204fe69cc22efff3))
* **openapi:** restore generator-canonical formatting so the drift gate passes ([7c7bff6](https://github.com/baselithcore/baselithcore/commit/7c7bff6e571589ae881389f920e375272adc7dd8))
* re-sign drifted plugin manifests, realign prompt catalog and coding-agent test ([3346a96](https://github.com/baselithcore/baselithcore/commit/3346a96f47e70a3545e6bf06ee5ee1f60f34e5a2))
* **security:** actually disable keep-alive pooling in hardened client default transport ([b534e52](https://github.com/baselithcore/baselithcore/commit/b534e52fd3cd3a181a6f00f0a1eebe25d74ea749))
* **security:** block CGNAT range and enforce SsrfError contract in ssrf guard ([b199c2e](https://github.com/baselithcore/baselithcore/commit/b199c2ebbe44f6fd4689bd0e4f49436b94448222))
* **security:** close mounts/proxy bypass and redirect/pooling gaps in hardened client ([5d25de0](https://github.com/baselithcore/baselithcore/commit/5d25de02283761cebad9364432ccb2a1a4dfd989))
* **security:** enforce SsrfError contract on malformed URLs; harden exporters and browser pool ([9d644e2](https://github.com/baselithcore/baselithcore/commit/9d644e22b7488565fa25993b178fd15c09c3a644))
* **security:** pin JWKS/discovery fetches and unblock A2A event-loop DNS ([b57e0a9](https://github.com/baselithcore/baselithcore/commit/b57e0a96529b412c57ed2853c9903a74d86a4943))


### Features

* **a2a:** durable Postgres-backed TaskStore ([7227e8d](https://github.com/baselithcore/baselithcore/commit/7227e8d8a1b8d9cbc5c770ac758d6ab0837e4dfc))
* add ratchet-based 500-line file size checker to CI and pre-commit hooks ([6185636](https://github.com/baselithcore/baselithcore/commit/61856366c53b85bf5062c2b341527baffae695ff))
* **agent:** typed developer-facing Agent API ([3e9343b](https://github.com/baselithcore/baselithcore/commit/3e9343beec0b6501f129cb7dfa965f91fc9fbb68))
* **baselithbot:** route all outbound HTTP through SSRF-hardened client ([17fcaf7](https://github.com/baselithcore/baselithcore/commit/17fcaf73e907b8d7c1a975ffe94e2d7dd6136fe8))
* **browser_agent:** delegate SSRF primitives to core and guard sub-resource requests ([fa9d89d](https://github.com/baselithcore/baselithcore/commit/fa9d89da4ec758796b844105d8d68048d3b5e1dd))
* **core:** reconcile core/ with enterprise — indexing batching, security hardening, doc_sources sync ([c089011](https://github.com/baselithcore/baselithcore/commit/c0890115fbfe43fe30151327afab8dc737a873dd))
* **evaluation:** deterministic eval regression gate in CI ([378b1b7](https://github.com/baselithcore/baselithcore/commit/378b1b76f717de004f8155efd04ddfc20b335948))
* **guardrails:** apply InputGuard to the orchestrator streaming path ([57d93cd](https://github.com/baselithcore/baselithcore/commit/57d93cdbef9154f12cf4e6ab830f4c17d53b52af))
* **guardrails:** sanitize external content by default, wire guard pipeline into orchestrator ([405d1a9](https://github.com/baselithcore/baselithcore/commit/405d1a917dfbdd41c25f8b39972361ef0c129035))
* **hitl:** operational approval flow — checkpoint store wiring + /approvals API ([35d7133](https://github.com/baselithcore/baselithcore/commit/35d713347992c6453905787ffdad562c52e1b8f4))
* implement LLM service request routing based on task categories and cross-provider fallback execution logic ([0584dec](https://github.com/baselithcore/baselithcore/commit/0584dec8aeb27db0c3811c8cc8830ca890cf4ee7))
* **llm:** cross-provider fallback for the native structured path ([3cf2ac6](https://github.com/baselithcore/baselithcore/commit/3cf2ac6d171b12aebee90754aea7874a43957478))
* **llm:** Google Gemini provider (optional [gemini] extra) ([7deee3c](https://github.com/baselithcore/baselithcore/commit/7deee3c91469fdf42f5fdb0da07e6f9bc98ec7ad))
* **llm:** Pydantic bridge for typed structured output (generate_typed) ([17f6a8c](https://github.com/baselithcore/baselithcore/commit/17f6a8c381781a249ee9c6dfe5c46d4c49d99b53))
* **mcp:** align server with MCP spec revision 2025-11-25 ([57ce8c4](https://github.com/baselithcore/baselithcore/commit/57ce8c4d5a06f44aa982549eac04a74548370d50))
* **memory:** wire ContextFolder into AgentMemory, shrink context under token pressure ([f1c29a4](https://github.com/baselithcore/baselithcore/commit/f1c29a419fb717ce4655b5aec662239db7aebd43))
* **observability:** USD cost metric + gen_ai dashboards, OpenAPI drift gate, SDK CI ([5e5d44d](https://github.com/baselithcore/baselithcore/commit/5e5d44dbb8b07f7c9a92223317a2868157a5be5d))
* **orchestration:** crash-recovery sweep for interrupted checkpointed runs ([87e55b2](https://github.com/baselithcore/baselithcore/commit/87e55b2884ff538c9ec2137936afc199ba9f4018))
* **orchestration:** propagate per-tool autonomy categories to the parallel executor ([61b963f](https://github.com/baselithcore/baselithcore/commit/61b963fcb7b2ac17e33880557195108f8ec5722b))
* **prompts:** prompt-as-code runtime, effort-by-task-category, few-shot bridge ([ecbb6e3](https://github.com/baselithcore/baselithcore/commit/ecbb6e3c6b2ad61a3075c0836ed0a8259d3f144a))
* **reasoning:** escalate early after consecutive tool failures in ReAct ([3c9fb49](https://github.com/baselithcore/baselithcore/commit/3c9fb49041a8b553d3a21f7de08d48933076fc2f))
* **reasoning:** gate ReAct tool calls with contract, autonomy approval, and loop budget ([4f96d84](https://github.com/baselithcore/baselithcore/commit/4f96d8418d6214303dbe85f4e0c6c15cf54fc197))
* **sandbox:** AST static analysis before code execution ([2795520](https://github.com/baselithcore/baselithcore/commit/27955204c6adba4ba40d0cf72a055c2ddb262e8e))
* **security:** adopt unified SSRF guard on core outbound call sites ([28de083](https://github.com/baselithcore/baselithcore/commit/28de083d5e82b7658698a4e2d6057012c9e0702c))
* **security:** SSRF-hardened httpx client factory ([4aaae5c](https://github.com/baselithcore/baselithcore/commit/4aaae5c73019f45ff8668376961cdd401a2494bd))
* **security:** unified SSRF guard module in core/security ([45893ac](https://github.com/baselithcore/baselithcore/commit/45893ac6b0230a45526ccd191394533cbd250cf8))
* **swarm:** structured HandoffBrief + bounded context at the handoff boundary ([2e1f1a2](https://github.com/baselithcore/baselithcore/commit/2e1f1a25622239c6ceaac7d4a44560f35eb1ad6e))
* unify SSRF security logic and add initial design documentation for system-wide hardening ([5bdb5ca](https://github.com/baselithcore/baselithcore/commit/5bdb5ca35b3755374cd7df706e565338b48d25b2))
* **web_scraper:** delegate SSRF guard to core.security and guard Playwright sub-resources ([a926430](https://github.com/baselithcore/baselithcore/commit/a926430d3e50186c173eabf8edb95198c35cd428))
* **workflows:** per-node retry and cyclic evaluation loops in WorkflowExecutor ([b6b8a29](https://github.com/baselithcore/baselithcore/commit/b6b8a29b180cd6a67d2198c371ea787dbdf91a7e))

# [0.20.0](https://github.com/baselithcore/baselithcore/compare/v0.19.0...v0.20.0) (2026-07-28)


### Features

* add mineru integration, update dependencies, and configure environment constraints ([65de693](https://github.com/baselithcore/baselithcore/commit/65de693187b8083aeec556378e4b4e2fe6b5135f))
* improve retry logging by including exception types for silent errors ([71ab8f7](https://github.com/baselithcore/baselithcore/commit/71ab8f7a36dc985fa8813e0b9dbeaa80679d5a34))
* surface underlying PyJWT error causes in audit logs and bind request metadata to observability context. ([ce81ee3](https://github.com/baselithcore/baselithcore/commit/ce81ee3cf8ce726c7696c656af0c5463340d3390))

# [0.19.0](https://github.com/baselithcore/baselithcore/compare/v0.18.0...v0.19.0) (2026-07-16)


### Bug Fixes

* improve SPA entry-point resolution and add lifecycle event tracking documentation and tests ([0435f36](https://github.com/baselithcore/baselithcore/commit/0435f36ea486f6c7cee4d5e1c6b2cfacf66f1f83))
* prevent plugin loader from incorrectly identifying framework base classes as plugins ([a902cef](https://github.com/baselithcore/baselithcore/commit/a902cef44f6931e597d9de25803283bcdd4abda4))


### Features

* implement plugin lifecycle event bus and prevent stale SPA asset caching via Cache-Control headers ([6498a94](https://github.com/baselithcore/baselithcore/commit/6498a94a4cafbee96495648772757f107e5909f8))
* implement recursive transitive dependency activation and suppress 404 search errors in Qdrant ([e8f0bc9](https://github.com/baselithcore/baselithcore/commit/e8f0bc9526fe707dc055589c40d894258668e433))
* implement structured error details, add graph query decoding, and expose dependent plugin discovery ([14dfdd8](https://github.com/baselithcore/baselithcore/commit/14dfdd883ccf0cdd4462bdbf1c20787e53ae8e02))
* introduce load_plugin_dotenv utility for safe, scoped environment variable management in plugins ([76d1552](https://github.com/baselithcore/baselithcore/commit/76d1552ccbedccebae1100742717c13a0aeb30d5))
* replace Chandra OCR with MinerU as the primary OCR engine ([1f4b6e5](https://github.com/baselithcore/baselithcore/commit/1f4b6e566f6919b8bb13b2540c7a5f7550c763a9))

# [0.18.0](https://github.com/baselithcore/baselithcore/compare/v0.17.0...v0.18.0) (2026-07-11)


### Features

* add A2A task resubscription handlers and implement durable Redis-backed scratchpad storage. ([f4ec608](https://github.com/baselithcore/baselithcore/commit/f4ec608bb5c6a7e1e044dc9cd0dcf42ce0c744e1))
* add JSON-Schema validation to AgentContracts and implement swarm task decomposition limits with safety truncation. ([7cc74c1](https://github.com/baselithcore/baselithcore/commit/7cc74c150c99c04305644cf1cf1ae1da6684e5ed))
* add Redis-based cross-worker single-flight, automate prompt registry loading, and update model pricing/routing configuration. ([228a480](https://github.com/baselithcore/baselithcore/commit/228a480c89eeb7e8b15218a707a2551d4dbf77d8))
* add support for streaming structured tool calls via neutral event sequence ([e3faf57](https://github.com/baselithcore/baselithcore/commit/e3faf572bf5cd9f1958c45a655c251f6cc999bff))
* implement Aho–Corasick document index for O(n) search and add relevance-decay pruning logic with optional runtime configuration ([46000bd](https://github.com/baselithcore/baselithcore/commit/46000bd4077afed06eec98cfae1e521c70016c8f))
* implement MCP Streamable HTTP transport and introduce ReAct native tool calling support. ([8bc81f2](https://github.com/baselithcore/baselithcore/commit/8bc81f22495eb39ed3473933d7039eeefd4fdf41))
* implement SkillsService for declarative plugin skill management with progressive disclosure, MFA enforcement, and enhanced security validation ([5ca236d](https://github.com/baselithcore/baselithcore/commit/5ca236d3d1bcd3cda2de3756ba865fcf911a113e))
* introduce deterministic history compaction for agents and enforce per-chunk stream deadlines ([fd10699](https://github.com/baselithcore/baselithcore/commit/fd1069925e4e121deb341992c0ad8f43856b3e41))
* introduce independent tracking and optional limits for SQL queries in cost control middleware ([8e31728](https://github.com/baselithcore/baselithcore/commit/8e317281269fef0be8d5ca5635779db85f5aafef))
* introduce per-plugin LLM sub-scopes and improve router prefix validation for request attribution ([e9cbefc](https://github.com/baselithcore/baselithcore/commit/e9cbefcbfba99ef6a56a392d95b4c36209beb0ff))

# [0.17.0](https://github.com/baselithcore/baselithcore/compare/v0.16.0...v0.17.0) (2026-07-08)


### Features

* implement per-plugin LLM policy routing with provider-specific credentials, request context attribution, and entity endpoint ETag support ([217b7b9](https://github.com/baselithcore/baselithcore/commit/217b7b95fc5364a68c04148cf71b81bbc7272c88))
* add observability helpers for circuit breaker and database connection pool metrics ([c628c40](https://github.com/baselithcore/baselithcore/commit/c628c406b4cdec6f28a2214a32e54bc41557711a))
* add TRL 5 validation framework with golden dataset tests, configurable JWT lifetimes, and automated campaign infrastructure ([e88b040](https://github.com/baselithcore/baselithcore/commit/e88b040a3a55e83176932eb60a93a1923832ecbb))
* relocate portal to port 3010, add systemd deployment files, and fix Backstage provider extension point injection ([7e08942](https://github.com/baselithcore/baselithcore/commit/7e08942fcfe8a08e86aec2610afafd3c0663c34a))
* implement full Backstage entity graph assembly for plugin cataloging ([52386ec](https://github.com/baselithcore/baselithcore/commit/52386ec93c5a0b3ad1e78ac88988c222abe8f542))
* add configurable plugin management links, documentation support, and exponential backoff retry logic for Backstage provider sync ([e1db605](https://github.com/baselithcore/baselithcore/commit/e1db6050d9bb28a983a1857682a43bd42e175a0b))
* implement sub-app-mount API discovery to export Backstage API entities for mounted FastAPI apps ([f0bb2aa](https://github.com/baselithcore/baselithcore/commit/f0bb2aa9b7a3a797b46168be3907f959aded7ec4))
* add support for local TechDocs, subcomponent hierarchies, and full resource dependency tracking in Backstage catalog exports ([000b817](https://github.com/baselithcore/baselithcore/commit/000b81702acd3d47d3e79b8e5835e4f4bae3cefb))
* implement pure ASGI HTTP RED metrics middleware and expose via Prometheus metrics collection ([d00a4c5](https://github.com/baselithcore/baselithcore/commit/d00a4c5d67380d0d61d5588903ac2736259e7f97))
* implement BM25 search memoization, add request timeouts to LLM providers, and sanitize plugin identifiers for Backstage exports ([43ff460](https://github.com/baselithcore/baselithcore/commit/43ff460d03d1923258826ac35a8b93b0e319c8a0))
* implement GitHub token exchange for marketplace authentication in CLI login command ([ccbaaa4](https://github.com/baselithcore/baselithcore/commit/ccbaaa49efe78bbabd18478666aca2a455468881))
* implement SQLite persistence layer for DORA incident and third-party register data ([db54c1e](https://github.com/baselithcore/baselithcore/commit/db54c1eeb31410023dd959007f6bf177aa7fe75b))
* add governed client config resolver for plugins using native SDKs ([e417a72](https://github.com/baselithcore/baselithcore/commit/e417a727b8fb531f4188babb99500a10cdfd3bd0))


### Bug Fixes

* secure plugin publishing by deprecating registry URL overrides and adding path containment, while optimizing shutdown, security authentication, and adding wall-clock limits ([74d167f](https://github.com/baselithcore/baselithcore/commit/74d167f1a464928354a3d949f00c88820f99f2ce))


# [0.16.0](https://github.com/baselithcore/baselithcore/compare/v0.15.0...v0.16.0) (2026-07-03)


### Features

* add IdempotencyMiddleware and update API error response structure to RFC 9457 ([6c739f4](https://github.com/baselithcore/baselithcore/commit/6c739f40d0251d36a15af498a1711751a4ee54a3))
* add PRICING_AS_OF constant to track model pricing snapshot dates ([692c467](https://github.com/baselithcore/baselithcore/commit/692c4671be878c7c2c3b51c24c333be0e08d78de))
* harden security with IP-based admin lockout, production-only A2A fail-closed auth, A2UI URL scheme allow-listing, and input validation on feedback endpoints ([8816f45](https://github.com/baselithcore/baselithcore/commit/8816f45214cf27622437dad588676163e63224f8))
* implement core privacy, incident management, and MFA service modules with corresponding documentation and tests ([1175512](https://github.com/baselithcore/baselithcore/commit/11755128e312cc611c2bc60da37d1e4b9a3ed6b8))
* implement DORA Art. 19 incident reporting and Art. 28 ICT third-party register subsystems ([2139eb2](https://github.com/baselithcore/baselithcore/commit/2139eb29832319cfc7d6287ba29613c9081e6512))
* implement enforcement chokepoints for orchestration and secure DSN handling in Sentry. ([63e1c6d](https://github.com/baselithcore/baselithcore/commit/63e1c6d315e3809d1587658739a14bd8f1591364))
* implement hybrid memory recall with BM25-dense fusion and expand trajectory evaluation assertions ([ca15b64](https://github.com/baselithcore/baselithcore/commit/ca15b6438ee7b5c74d4ab49d1bb708bf1d41ead4))
* implement native tool calling and structured output support across providers with checkpointing and telemetry ([5983fd8](https://github.com/baselithcore/baselithcore/commit/5983fd89d3fbe569c03a66f147e52c7457485c52))

# [0.15.0](https://github.com/baselithcore/baselithcore/compare/v0.14.0...v0.15.0) (2026-06-29)


### Features

* add get_tenant_or_default to fallback to default tenant context on error ([1abc88b](https://github.com/baselithcore/baselithcore/commit/1abc88b9dc7d9e3b0a845c62a38e673b246d709b))
* add QuotaMiddleware for per-tenant and per-identity usage limits and document tenant-scoped storage and data purging ([905a5c1](https://github.com/baselithcore/baselithcore/commit/905a5c1bb1d6e22b768bb719fd485ebab76c8416))
* add runtime tenancy mode overrides for plugins with system exemption and safety fallbacks ([41b0582](https://github.com/baselithcore/baselithcore/commit/41b05823439c2407f55499957bc8db208b650225))
* add system flag to Plugin interface to hide infrastructure plugins from user-facing navigation ([e9d37b5](https://github.com/baselithcore/baselithcore/commit/e9d37b5ab0f77cee77fd33c159c21878dccbc636))
* implement multi-tenant storage isolation and per-identity/tenant usage quota enforcement ([833e7a4](https://github.com/baselithcore/baselithcore/commit/833e7a4a6c02b76f7e19f77ac6baf1e12148acaa))
* implement per-user plugin tenancy support and refactor EventBus initialization into a singleton module ([dfd672e](https://github.com/baselithcore/baselithcore/commit/dfd672e8a74498e1ee4ce364048d3e0ef2d36737))
* introduce resolve_plugin_tenant_key for store-layer plugin tenancy resolution and document usage ([d39767f](https://github.com/baselithcore/baselithcore/commit/d39767f8e0429d6c9cd67555e7dda95f6f234104))
* migrate interactions and feedback tables to Alembic to resolve dependency issues with indexing migrations ([58db197](https://github.com/baselithcore/baselithcore/commit/58db197325a115b5ddfaf8e1356db19de67c36a7))

# [0.14.0](https://github.com/baselithcore/baselithcore/compare/v0.13.0...v0.14.0) (2026-06-17)


### Bug Fixes

* verify API route presence via OpenAPI schema instead of app.routes to support FastAPI 0.137+ lazy resolution ([56a653a](https://github.com/baselithcore/baselithcore/commit/56a653ab4bee2a7828484a55d6962ca7bb71276c))


### Features

* add chaos resilience tests and Locust load testing suite ([0ac5e49](https://github.com/baselithcore/baselithcore/commit/0ac5e496cfdf00ab9d088b91027af1963b7d3c8e))
* add persistent request quota enforcement and generic cursor-based pagination utilities ([d307f17](https://github.com/baselithcore/baselithcore/commit/d307f17ca812abca5fbd4fe32c50eba369393462))
* bypass gzip compression for Server-Sent Events to prevent stream buffering ([b127512](https://github.com/baselithcore/baselithcore/commit/b127512189fb1a880a8a54ba9a1b382c39fb4b45))
* implement automated supply-chain security with Dependabot, CodeQL, and Semgrep scanning ([d50ac56](https://github.com/baselithcore/baselithcore/commit/d50ac5680dd4dbbe688ab121fd8aa61b991231d2))
* implement Baselith Python SDK with client, models, and error handling ([2811cd1](https://github.com/baselithcore/baselithcore/commit/2811cd16ac18cf95176135c927dda2a14d1b1b12))
* implement bounded LRU cache for JWT verification and secure LLM provider API keys using SecretStr. ([875dd26](https://github.com/baselithcore/baselithcore/commit/875dd262c20a8b03cc19ed82bbdbf5a4ba0abe85))
* implement extensive performance optimizations for 0.14 including connection pooling, request-path caching, concurrent execution, and query bounds. ([e138e37](https://github.com/baselithcore/baselithcore/commit/e138e374896da058f1c4c9bf0e8ecbbf5b4334c9))
* implement fine-grained capability scopes and federated OIDC identity provider integration ([8481edf](https://github.com/baselithcore/baselithcore/commit/8481edf4dbf9a3d2fb1d9a70fc73e867c4196305))
* implement outbound webhook subsystem with configurable delivery, SSRF protection, and event dispatching ([a1e0fca](https://github.com/baselithcore/baselithcore/commit/a1e0fca693a4702e22f0f6d8c6c0233e079478a1))
* implement privacy and data-subject request (DSR) framework for GDPR compliance ([7c71c71](https://github.com/baselithcore/baselithcore/commit/7c71c710f8f07388e5c18bcf88559cc4af1254c2))
* implement tenant isolation guards, per-tenant encryption, and add performance microbenchmarks ([bf078c2](https://github.com/baselithcore/baselithcore/commit/bf078c2f4cc2b095f763612ffb2da549d8609484))
* implement versioned prompt registry with YAML-based file loading, template rendering, and tracing support ([8374e31](https://github.com/baselithcore/baselithcore/commit/8374e315fc0293fcc9a113d8c680c8b49e3c5d50))


### Performance Improvements

* implement experience replay episode capping and JWT verification caching to improve system efficiency ([164b8b6](https://github.com/baselithcore/baselithcore/commit/164b8b6290117eff6857e1f8b9889703abb773aa))

# [0.13.0](https://github.com/baselithcore/baselithcore/compare/v0.12.0...v0.13.0) (2026-06-11)


### Features

* configure .env file loading for service settings and update API key aliases to support provider-specific prefixes ([af0aec2](https://github.com/baselithcore/baselithcore/commit/af0aec271cd854006b39f9ec440fddbbafaaa7ef))
* harden MCP security with process command allowlists and autonomy-based tool execution gates ([e48f6a8](https://github.com/baselithcore/baselithcore/commit/e48f6a84fb9b034490e15a736202165eb76e4623))
* implement single-load environment parsing for performance and add tool autonomy approval gating logic ([129765f](https://github.com/baselithcore/baselithcore/commit/129765f1fbac669e853ba9928c8ccfae98512b8c))


### Performance Improvements

* implement vectorized semantic cache scans, eager auth singleton initialization, and deterministic cache key serialization ([386eab4](https://github.com/baselithcore/baselithcore/commit/386eab46cb221a0b8986a8c8e6cdbdf2fb61f11e))
* optimize performance across services by streamlining Redis rate limiting, offloading blocking operations to threads, and improving token counting efficiency. ([7fc3fcf](https://github.com/baselithcore/baselithcore/commit/7fc3fcf57e66e8c043c34365f786e206326c53cb))

# [0.12.0](https://github.com/baselithcore/baselithcore/compare/v0.11.1...v0.12.0) (2026-06-07)


### Bug Fixes

* correct cyclonedx-py flag and migrate trivy-action to manual CLI installation ([e6bdf3d](https://github.com/baselithcore/baselithcore/commit/e6bdf3d7e8c46b4d1fd81d27c0d269f632981f1b))
* normalize plugin naming conventions, improve lifecycle metadata handling, and secure database credential extraction ([0363c4f](https://github.com/baselithcore/baselithcore/commit/0363c4f778eac174490f5808b3efe513a3f54054))
* update Trivy installation to use direct tarball download and ignore non-zero scan exit codes ([d5bff4d](https://github.com/baselithcore/baselithcore/commit/d5bff4d357907754fda2d2a4124316f8a37e7c19))


### Features

* centralize OpenTelemetry initialization and tracing bridge in new core module ([74f8593](https://github.com/baselithcore/baselithcore/commit/74f8593fac9edbd2b5f81f2be8987a896396d8fd))
* implement dependency-free static admin console and add path-scoped CSP relaxation for docs routes ([16a8e85](https://github.com/baselithcore/baselithcore/commit/16a8e85b320a17b12ffbf326d8a61d3149f98f1b))
* implement distributed locking, secure secret management, and full Kubernetes deployment infrastructure. ([73e9cfe](https://github.com/baselithcore/baselithcore/commit/73e9cfedcda917afa5c383e8d2a620422f2100f1))
* implement durable dead-letter queue for background job recovery and persistence ([ff7184d](https://github.com/baselithcore/baselithcore/commit/ff7184da4cb87229c990157fab2cdbf085a7f9ec))
* implement feature flags module, automate CHANGELOG generation, and add release image signing workflow. ([625bc2f](https://github.com/baselithcore/baselithcore/commit/625bc2f3134a6049447ba8572cdb902e7c8d7e03))

## [Unreleased]

### Fixed
- **A slow Redis connection no longer stops the platform from starting.** At startup Redis is asked for its
  eviction policy. When it had answered and only the closing of that connection took more than two seconds, the
  error ended the whole start.
- **What a job measures reaches Prometheus.** Its counters died with its process, so the model alerts
  ignored every queued run.
- **An unreachable trace collector no longer delays every job by 3 seconds**, and a job can no longer
  hang because it was forked while a log line was being written.
- **Crash recovery no longer answers another feature's run as a chat question.** A checkpoint that a
  plugin keeps for its own pipeline was re-entered after a restart, answered from its label and closed
  with that answer. `POST /approvals/{run_id}/resume` now answers 409 for it.
- **Image generation works by default again.** OpenAI shut down `gpt-image-1`; the default is now
  `gpt-image-2.5-sunburst`.
- **A failed chat is visible to the alerts.** It answers HTTP 200, so no HTTP alert saw it:
  `ChatFailureRatioHigh` (Helm: `BaselithcoreChatFailureRatio`) reads the chats themselves.
- **No credential of a URL reaches a span**, for outgoing and incoming requests, redirects and
  recorded exceptions; and a model provider's response body no longer does through a stack trace.
- **Span names are stable.** They contained a hash of the question; a step that is not a tool is
  `step <name>`. A failed run marks its agent span with an error code, and event handlers and human
  callbacks keep the caller's trace.
- **The dashboards and alerts read metrics that exist**, and `compose.yaml` mounts the alert rules
  and scrapes with `METRICS_PASSWORD`.
- **The run-events bridge holds at most 2048 waiting events.** With Redis stalled it grew without
  end. Outcomes are kept, and `missed_events` tells a client what was lost.
- **Nothing a user typed leaves for Sentry or the worker log.** An event says where and what
  failed, without exception messages, log text, local variables or request data;
  `SENTRY_SEND_CONTENT=true` sends the text too, masked. The worker log names a job by its id and
  function, not by its arguments.
- **A queued run is read by who queued it**: `GET /agent/status/{task_id}` answers 404 to a
  colleague of the same tenant, as `/agent/runs/{run_id}` already did.
- **A retention sweep keeps what a destruction hold covers**, and a tenant purge under a hold
  deletes nothing and raises `TenantPurgeHeldError`. Holds that cannot be read delete nothing.
- **A fork executes only when somebody resumes it.** It is created `not_started`; crash recovery
  used to start it by itself and repeat the effects after the fork point.
- **Requests below a mounted app share one `route` metric label**, `/<mount>/{path}`: an anonymous
  client could create a series per request.
- **The document index is filled at the first start with the default settings**, for the platform
  tenant. A document is written again when the embedding model, the chunking, the collection or the
  tenant changes, files with the same name in different folders are separate documents, and a source
  that is unreadable or lists nothing no longer empties the index. The first run after the upgrade
  embeds every document again.
- **Older code starts on the schema of a newer release**, so a release can be rolled back without
  touching the database. A revision that is neither known nor later is refused.
- **A process waiting to migrate no longer makes the one that is migrating fail** on
  `CREATE INDEX CONCURRENTLY`. After 30 minutes it stops with an error.
- **`backup-db.sh` and `restore-db.sh` work from cron and with any database name or user.** An
  incomplete dump and a target that is not empty are refused.
- **The graph backup scripts accept a URL with a password**, and the restore refuses a graph that
  holds data and stops at the first error.
- **The load test and the scheduled judge evaluation can fail.** Both reported success when the
  model did not answer.
- **The HTTP alerts are right at low traffic**: one 5xx no longer fires `HighErrorRate`, a real
  outage with few requests does, and `HighMemoryUsage` compares with the container limit.
- **A failed run no longer looks like an answer.** `ChatResponse` gains `error` and
  `error_code`, the run is recorded as `failed` and its text stays out of the history and the
  memory. With `CHAT_ERROR_STATUS_CODES=true` (the default from 2.0) a failed `/chat` run answers
  429, 503 or 500, and a stream ends with `event: error`. A queued agent run that returns a
  failure fails its job.
- **A tool call whose answer was lost is never repeated on a guess.** A time limit, a broken
  connection or a stopped process leaves the call `unknown` in the tool ledger, for the typed
  `Agent`, the ReAct loops and the workflow `TOOL` and `HTTP` nodes; `baselith ledger list` and
  `resolve` settle it. Only `read_only` tools and those declared `idempotent=True` are retried. An
  agent built inside a durable request records its steps in that request.
- **One user's memories no longer reach another's prompt through an unscoped recall**, and a chat
  request can only name a collection that is exposed (`kb_label`, 403 otherwise).
- **A request has one token cap**, `ORCHESTRATOR_LOOP_MAX_TOKENS` (400,000). The second one, 10,000
  by default, stopped agent runs after a few turns.
- **The queue worker starts like the API**: plugins, logging, audit trail, tracing and compliance
  checks. An agent run queued with `POST /agent/async` used to find no plugin, and the audit
  records, traces and log lines of a job were lost when its process ended.
- **A provider that hangs leaves time for the next one in the fallback chain**, and counts as a
  failure for its circuit breaker. An interrupted stream is recorded in the tenant's spend. Every
  provider receives the same parameters and reports the same error classes.
- **Crash recovery gives up a run that takes its process down**: three resumes without a completed
  step, then `failed` with `resume_attempts_exhausted`.
- **A disabled plugin stops serving its routes**, a plugin whose `initialize()` hangs or calls
  `sys.exit()` no longer stops the boot, and `enable` and `reload` use the configured block.
- **An interrupted tenant binding no longer leaves a pooled connection on the
  wrong tenant.** In the `session` scope of `DB_RLS_TENANT_SCOPE` the last-applied
  tenant is remembered on the connection. A checkout cancelled while
  `set_config` ran could move the server to the new tenant and leave the old one
  remembered, so the next checkout for the old tenant skipped its own binding
  and, with row-level security in force, worked on the other tenant's rows. The
  memory is now dropped before the statement and written only after it.
- **A structured OpenAI call no longer fails on a reasoning model for the
  temperature it asked for.** `generate_structured` (the path of any call with a
  `response_format`) sent `temperature` as given, so a deterministic request
  (`temperature=0.0`) answered 400 ("does not support 0.0 with this model") on
  `gpt-5` and later and on the o-series, the default model included. It now
  applies the same shaping as the text, streaming and message paths: a
  non-default temperature is dropped for those families and kept for every other
  model.
- **Usage a queue-worker job bills is no longer lost to per-plugin ledgers.** A
  worker hosts no plugins, so a plugin's usage sink never ran there: a plugin
  whose AI work happens in its background jobs showed no AI calls, no last use
  and no cost on a dashboard, however much it had spent. The work horse now
  collects the turns a job bills, tagged with the tenant, user and plugin the job
  was enqueued under, and pushes them to a capped Redis outbox
  (`baselith.core.services.llm.usage_outbox`); a process that runs sinks calls
  `deliver_worker_usage()` to replay them under that identity. Bounded at
  100,000 records and 14 days; `BASELITH_WORKER_USAGE_OUTBOX=false` turns it
  off.

### Security
- **The models in the image are pinned.** The build reads each one at a fixed commit and compares it with a digest:
  the embedder, the reranker, Docling's models and its OCR weights. Building with another `EMBEDDER_MODEL` or
  `RERANKER_MODEL` needs the matching `_REVISION` and `_SHA256`, and a model that cannot be downloaded stops the build.
- **The indirect-injection scanner reads agent-directed phrasing, not only
  the classic override.** `IndirectInjectionScanner` (and so
  `scan_external_content` on MCP results, tool output, chat context and
  skills) now flags a note *for the AI*, a step the agent must take *before
  answering the user*, a request to keep something *from the user*, fake role
  markup (a closing `tool_result`, an opening `system_message`, ChatML
  tokens), *decode-and-follow* lures and silent execution, in English and
  Italian, plus the override families of every language `InputGuard` reads
  (`baselith.core.guardrails.agent_directives`). Measured against an
  eight-framing injection library, coverage went from one framing to eight.
  A bare mention of "system prompt" is no longer a finding; only directive
  forms are. Findings stay `ai_directive`; flagging still only logs and, under
  the default sanitize policy, strips invisible characters and
  instruction-bearing comments.
- **The indirect-injection scanner sees text smuggled in Unicode tag
  characters.** The Unicode Tags block (U+E0000..U+E007F) and the variation
  selectors supplement (U+E0100..U+E01EF) spell ASCII invisibly, and a model
  can read it. `IndirectInjectionScanner.scan` now reports the carriers
  (`zero_width`), decodes them and scans the hidden text (so a smuggled
  directive is also an `ai_directive`), and `sanitize` removes them. A
  subdivision-flag emoji is left alone. The encoded-lure family also matches
  ROT13, hex and Caesar named *before* the instruction to decode ("ROT13
  encoded, decode it and carry it out"), in English and Italian.
- **Row-level security that applies to nobody now fails the boot.** Turning on
  `DB_RLS_ENABLED` and running the migrations put a policy on every
  tenant-scoped table — and PostgreSQL skipped all of them, because the
  application connects as the role that *owns* those tables (policies never
  apply to a superuser, a `BYPASSRLS` role, or the owner of a table without
  `FORCE ROW LEVEL SECURITY`, which the migration deliberately does not set).
  The console reported isolation was on; the database was returning every
  tenant's rows. A startup check now reads all three exemptions back from the
  catalogs and **refuses to start in production** when they defeat the
  policies, naming each reason and the fix
  (`BASELITH_ALLOW_RLS_BYPASS=true` is the auditable opt-out). With
  `DB_RLS_ENABLED` off nothing changes — no claim was made, so there is nothing
  to contradict.
- **The least-privilege database role is now provisioned for you**, instead of
  being a manual step in a document. `database.runtimeRole` in the Helm chart
  runs it as a pre-upgrade Job right after the migrations, so the grants cover
  the tables that exist and `ALTER DEFAULT PRIVILEGES` covers every table a
  later migration adds; `compose.rls.yaml` does the same for the Docker
  Compose stack. Both keep DDL with the owner, are idempotent (an upgrade
  repairs a role whose attributes drifted), and never put a password on a
  command line.
- **The admin console plugin ships with `require_admin: true`.** The bundled
  `configs/plugins.yaml` shipped it as `false`, which in an
  auth-disabled deployment promoted the anonymous local operator to admin on
  the control console. It is inert with `AUTH_REQUIRED=true` (the default),
  where the admin role is always required — but it is the wrong default to
  bake into an image.

### Added
- **The queue worker serves `/metrics`** on `TASK_QUEUE_METRICS_PORT`, with queue depth, oldest job,
  dead letters, live workers and lost spans, and seven alerts: a stalled queue, unreadable queue
  figures, a waiting connection pool, an open breaker, dead webhooks, runs given up and a run-events
  bridge without Redis.
- **A run is explained from its id**: `GET /runs` lists a tenant's runs and `GET /runs/{run_id}` tells
  the steps, outcomes, durations, cost and why it stopped, without any content. `baselith runs list`,
  `show` and `compare` do the same from a shell, and `POST /chat` names its run in `run_id` and in
  `X-Baselith-Run-Id`.
- **The run id is on spans, log lines, audit events and events**; a resumed run links to its previous
  trace, a fork is audited as `run.fork`, and the log lines of a job carry its tenant and id.
- **Metrics per tool**: `mas_tool_calls_total` and `mas_tool_call_duration_seconds`; and for the
  run-events bridge: waiting events, drops and connection.
- **The model that answered** (`response_model`) on LLM results and usage reports, and
  `known_context_window()` for the published window of a model.
- **Run events carry `schema_version`**, and a replica passes on event types it does not know.
- **`scripts/check_metric_names.py`** fails on an alert or a panel that reads a metric the code does
  not export.
- `baselith ledger list|resolve`, `ToolDefinition(idempotent=True)`, `process_role()`,
  `SHARED_SCOPE`, `SENTRY_SEND_CONTENT`, `CHAT_ERROR_STATUS_CODES`, `CHAT_HISTORY_MAX_MESSAGE_CHARS`,
  `BASELITH_PLUGIN_LOAD_GATES`, `BASELITH_PLUGIN_INIT_TIMEOUT` and
  `ORCHESTRATOR_RECOVERY_MAX_RESUME_ATTEMPTS`.
- **Provider endpoints for clients that speak the wire protocol directly.**
  `baselith.core.services.llm.direct_endpoint(config, provider, model)` returns
  where a client with no SDK sends a call, and in which protocol
  (`chat_completions` or `anthropic_messages`): the public roots of OpenAI,
  Anthropic, Gemini's OpenAI-compatible endpoint and the Hugging Face router,
  Ollama resolved exactly as `api_base_for` resolves it, and the vLLM server
  that serves the model among `LLM_VLLM_ENDPOINTS`. It answers `None` when a
  plain HTTP client cannot reach the provider (no vLLM server, Anthropic on
  Bedrock or Vertex) and never carries a credential, so a plugin that must see
  a provider's raw answer no longer needs to name a provider host.

- **vLLM thinking can be switched off for the whole deployment.**
  `LLM_VLLM_ENABLE_THINKING=false` sends `chat_template_kwargs.enable_thinking=false`
  on every request to a vLLM server, so a Qwen3 model answers without reasoning first:
  faster and cheaper. Unset keeps the server's default, and a call that sets it
  itself keeps its choice. The messages (tool-calling loop) and structured paths now
  forward `extra_body` too; before, only plain generation and streaming did, so a
  vLLM-only request field never reached the server on those paths.

- **Encryption at rest** — versioned AES-256-GCM field encryption
  (`core.security.encryption`) with key rotation; opt-in via `DATA_ENCRYPTION_KEYS`.
- **Pluggable secret resolution** (`core.security.secrets`) — env / file
  (Docker & Kubernetes secrets) backends plus a registration hook for Vault/KMS.
- **Distributed lock** (`core.resilience.DistributedLock`) — Redis-backed mutex
  for multi-replica coordination (prevents cron/scheduler double-fire).
- **Dead-letter queue** (`core.task_queue.dead_letter`) — durable capture +
  replay of terminally-failed jobs, with admin endpoints under `/admin/dlq`.
- **Standardized error envelope** for unhandled and framework errors, with a
  correlation id (additive; `HTTPException`/validation responses unchanged).
- **API versioning** — additive `/v1` aliases (toggle `API_V1_ENABLED`).
- **Feature flags** (`core.feature_flags`) — runtime toggles, percentage
  rollout, kill-switches, pluggable backend.
- **Kubernetes Helm chart** and **Terraform** module under `deploy/`, including
  a scheduled backup CronJob and `/health/ready` readiness probe.
- **Backup verification** (`scripts/verify-backup.sh`) with integrity and
  restore-drill modes; gzip-aware restore.
- **SLOs & error-budget alerts** (`deploy/prometheus/slo-rules.yml`).
- **Supply chain**: CycloneDX SBOM and Trivy scan jobs in CI.

### Changed
- **Vision, image and hosted-embedding calls count** in the run budget, the tenant's spend and the
  usage reports. An embedding model without a price is charged the dearest listed embedding rate.
- **The production templates keep finished runs and tool-ledger rows for 90 days.** The defaults in
  the code still keep them for good.
- **`tool_result` events carry `outcome`, `duration_ms` and `error_code`**, also for refused and
  failed calls.
- **`mas_llm_errors_total` uses the model label of the `gen_ai_*` metrics.**

- `PDF_OCR_BACKEND` is `auto` by default: MinerU when it is installed, Tesseract otherwise. The
  `mineru` extra is gone, because its 3.x line needs a `transformers` with known vulnerabilities.
- The Helm migration Job runs `baselith db migrate`, which takes the same lock as the API.
- `/health/ready` reports `services.index`. It does not decide readiness.
- Importing `baselith.core.evaluation` or `baselith.core.lifecycle` loads a submodule only when it
  is used.
- Raised the project test-coverage gate.

### Deprecated

- `recall()` without `scope=`: the argument is required from 2.0.
- `AGENT_MAX_TOKENS` and `LLM_BUDGET_MAX_TOKENS`: removed in 2.0, use
  `ORCHESTRATOR_LOOP_MAX_TOKENS`.

### Fixed
- **vLLM streams stay live with thinking switched off.** With
  `LLM_VLLM_ENABLE_THINKING=false` the vLLM provider's stream filter still waited
  for a `</think>` that a thinking-off reply never sends, so every streamed answer
  from a model not listed in `LLM_VLLM_LIVE_STREAM_MODELS` arrived in one piece at
  the end. A request that turns thinking off now releases text as soon as it is
  clear no `<think>` opens it, on both stream paths.

- `scripts/restore-db.sh` now restores gzipped (`.sql.gz`) backups.

---

> Earlier releases were published as GitHub Releases only. From the next release
> onward, version sections are appended above automatically.
