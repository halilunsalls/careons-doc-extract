# Document AI Gateway — V4

A provider-neutral, authenticated OpenAI-compatible **subset** for an existing vLLM server. Domain prompts, categories, model selection, output formats and business validation belong to the caller (e.g. an agent or MS Flow). No CareOns prompt, classification taxonomy, or signature schema is embedded in the runtime.

## API

- `GET /health` — readiness, authenticated.
- `GET /v1/models` — list models served by vLLM.
- `POST /v1/chat/completions` — JSON request, with optional document and document_processing extensions.

All endpoints require `Authorization: Bearer <DOC_EXTRACT_API_KEY>`. Expose only the gateway via a trusted HTTPS reverse proxy, not the underlying vLLM port. Pass the Authorization header through; do not expose vLLM directly. The V3 `POST /extract` endpoint is intentionally removed.

### Normal inference

```json
{
  "model": "nvidia/Qwen3.8-27B-NVFP4",
  "messages": [{"role": "system", "content": "Return a JSON object."},
               {"role": "user", "content": "Summarize this synthetic example."}],
  "temperature": 0,
  "max_tokens": 4096,
  "stream": false,
  "response_format": {"type": "json_object"}
}
```

The requested model is passed unchanged; only models already served by vLLM work. Upstream HTTP errors (including model-not-found) are returned without a successful result. The gateway does not load models automatically. The caller can use text or JSON responses.
Supported parameters: model, text messages (system/user/assistant), temperature, top_p, seed, stop, max_tokens or max_completion_tokens, reasoning_effort, response_format, stream=false, and optional chat_template_kwargs.enable_thinking (boolean; model-dependent). No arbitrary remote images, tools, streaming, URL fetching, or other API features. Unsupported keys produce 400 rather than being silently ignored. The upstream model must support parameters supplied by the caller.

### With a document

Append the custom document object to the same JSON body:

```json
"document": {
  "file_name": "example.pdf",
  "content_type": "application/pdf",
  "content": "<RAW_BASE64_FILE_CONTENT>"
}
```

Do not insert the base64 string into messages or use a data URI prefix. The gateway consumes this field and supplies images and native text to the upstream messages. A single-document request is the default. All pages must fit the configured image limit and model context; larger documents require explicit batched mode, or the API returns an error. There is no silent page truncation. Single mode does not infer a page-result aggregation contract.

Supported files:

| File | content_type |
|---|---|
| .pdf | application/pdf |
| .doc | application/msword (binary Word OLE only) |
| .docx | application/vnd.openxmlformats-officedocument.wordprocessingml.document |
| .md | text/markdown |
| Any supported extension | application/octet-stream (file_name required) |

Word and Markdown are locally normalized to PDF. Page numbering refers to the rendered PDF for non-PDF sources; fonts and layout may affect pagination. Embedded Markdown PNG/JPEG images supported; external resources rejected. LibreOffice and WeasyPrint are installed by deployment scripts.

### Batched document extraction

Caller supplies both instructions and the generic aggregation contract. Example with synthetic fields (not a required business schema):

```json
{
  "model": "nvidia/Qwen3.8-27B-NVFP4",
  "messages": [
    {"role": "system", "content": "Return a JSON object with title and pages. Each page contains page_number (absolute integer, 1-based) and summary. Return exactly one entry for each supplied page."}
  ],
  "temperature": 0,
  "max_tokens": 8192,
  "stream": false,
  "response_format": {"type": "json_object"},
  "document": {
    "file_name": "example.pdf",
    "content_type": "application/pdf",
    "content": "<RAW_BASE64_FILE_CONTENT>"
  },
  "document_processing": {
    "mode": "batched",
    "page_prompt": "Return ONLY an object with pages: an array of objects each containing page_number (absolute integer, 1-based) and summary. One entry per supplied page.",
    "merge_key": "pages",
    "page_identity_key": "page_number"
  },
  "chat_template_kwargs": {"enable_thinking": false}
}
```

The optional thinking argument is appropriate only for models whose chat template supports it; omit it otherwise.

- The first successful batch runs the original messages and establishes top-level fields. Later calls use only page_prompt (or page_messages, an array of text messages; not both).
- Later output must contain only the merge_key array. All array items must be objects with exactly one absolute page identity per supplied page; the gateway rejects duplicates, extras, and missing pages.
- Defaults: merge_key=pages, page_identity_key=page_number. Both may be renamed.
- If response_format is json_schema, supply a separate page_response_format for continuation batches. Both schemas are supplied by the caller; first schema must also permit partial page arrays because it validates the first batch and merged result. Local validation rejects non-local references and custom dialect/identifier keywords. For json_object, page_response_format defaults to json_object.
- Optional review_key: if configured, every returned page must explicitly have this boolean set to false. Otherwise that batch is split/retried; a remaining review flag fails the request. No domain-specific review logic.
- Adaptive DPI, native PDF text, estimated token-aware batching, context-limit splitting, invalid-output splitting, one singleton high-DPI retry. Native text over the per-page cap is omitted; page images remain available. The image/token estimate is heuristic, not an exact tokenizer measurement.
- Metadata is taken only from the first successful batch; later pages cannot correct it. To extract metadata found at the end, use a different explicit agent workflow.
- Failure after the retry returns 422 without publishing a partial extraction as complete.
- Arbitrary global reasoning, summarization, or classification across a long document is not automatically reducible to page-array merging. Use a suitable caller-managed map/reduce workflow for such tasks.

The final response is the upstream chat completion envelope, with merged JSON serialized in `choices[0].message.content` for batched mode. Usage is summed across successful upstream responses (including invalid outputs with reported usage; rejected requests or unknown usage cannot be measured). A top-level `document_processing` extension includes conversion details, page coverage, calls, retries, duration and omitted-native-text pages. In single mode, it reports completion of inference, not domain-level extraction accuracy.

### Agent adapter example (illustrative YAML)

```yaml
config:
  description: "Generic multimodal document extraction"
  models:
    - service: "vastai"
      provider: "openai"
      model: "nvidia/Qwen3.8-27B-NVFP4"
      temperature: 0.0
      max_tokens: 8192
      response_format:
        type: json_object

input_schema:
  document: dict

output_schema:
  title: str
  pages: list

prompt: |
  Extract a title and page summaries.
  Return JSON with title and pages, each with page_number and summary.
```

Configure service base URL as the gateway HTTPS URL ending in /v1 and inject its API key from the agent's secret store. The agent adapter renders prompt into messages; moves input.document into the top-level document field; and adds document_processing if required. Do not interpolate document.content into the prompt. Agent input_schema/output_schema are internal to the agent framework; only actual API fields go over HTTP. Gateway extension fields are not native OpenAI fields; an SDK may need extra_body, or use a raw HTTP request. Existing provider adapters must be updated to send the extension explicitly. For JSON schema validation at the gateway, send response_format.type=json_schema with a real JSON Schema.

## Deployment

### Existing vLLM server (including managed images)
- Keep vLLM bound to 127.0.0.1:18000.
- Set DOC_EXTRACT_API_KEY to a new private secret (24+ characters).
- Set VLLM_BASE_URL=http://127.0.0.1:18000/v1 if needed; set VLLM_API_KEY only if the upstream uses authentication.
- Run `bash scripts/start.sh` to install dependencies and start the gateway.
- For images that already manage vLLM using Supervisor, `provision.sh` clones the configured repository and installs the gateway service on port 18001; it does NOT launch a second vLLM.
- For the existing Vast.ai template, keep the provisioning URL and portal route to port 18001. Change MAX_OUTPUT_TOKENS from 4096 to 8192 if the agent requests 8192; don't exceed the configured model context. Existing /health path remains valid.
- Pin DOC_EXTRACT_REPO_REF to a tested commit SHA for production.
- Rotate any previously exposed runtime keys; use distinct gateway, portal and upstream keys.

### Standalone provider-neutral launch
Install compatible vLLM and Python. Set VLLM_MODEL and DOC_EXTRACT_API_KEY, then run `bash deploy.sh`. It starts one vLLM process and one gateway, checks readiness and shuts them down together. Optional REASONING_PARSER=qwen3 when appropriate for the selected model, TRUST_REMOTE_CODE=1 only when the model repository is trusted. The script uses a generated upstream key if none is supplied. Model compatibility and runtime flags are the operator's responsibility.

### Runtime variables

| Variable | Default |
|---|---|
| DOC_EXTRACT_API_KEY | required, 24+ characters |
| DOC_EXTRACT_PORT | 8081 standalone, 18001 provisioned |
| VLLM_BASE_URL | http://127.0.0.1:18000/v1 |
| VLLM_API_KEY | optional |
| DEFAULT_DPI / SCANNED_DPI / RETRY_DPI | 150 / 200 / 250 |
| MAX_PAGES_PER_BATCH | 5 |
| TARGET_INPUT_TOKENS | 24000 |
| MAX_CONTEXT_TOKENS | 65536 |
| MAX_OUTPUT_TOKENS | 8192 (per inference call) |
| MAX_FILE_BYTES | 52428800 (decoded) |
| MAX_DOCUMENT_PAGES | 500 |
| VLLM_TIMEOUT | 600 seconds per upstream call |

Align vLLM's image limit with MAX_PAGES_PER_BATCH and its model context with MAX_CONTEXT_TOKENS. Gateway handles one active request at a time; concurrent callers receive a retryable 503. The synchronous HTTP request remains open until the entire document finishes; very long jobs may exceed client/reverse-proxy timeouts. No async job queue is implemented.

## Local test

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

Tests use synthetic PDFs and a mocked vLLM endpoint; converter tests are skipped if real LibreOffice/Markdown dependencies are unavailable. Real inference, model compatibility and provider deployment require a separate smoke test.

To check a running gateway without a document:
```bash
curl -fsS http://127.0.0.1:18001/v1/models \
  -H "Authorization: Bearer ${DOC_EXTRACT_API_KEY}"
```

## Privacy and deployment limits

No external conversion API. Word conversion uses a temporary directory that is cleaned on normal completion. The gateway disables access logs and avoids logging documents or model outputs. It cannot guarantee no host/OS/provider logging or persistence. Run parsers/converters in a constrained, patched, non-root environment with egress restricted for document processing, and use TLS and approved storage/secret handling. Never deploy real sensitive healthcare data to a provider without the required data processing approval and safeguards. No real healthcare document is included in this repository.
