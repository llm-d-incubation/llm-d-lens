/** Reviewed source snapshot; deployment provenance is resolved separately by the planner. */
const REFERENCE_SOURCE = { repository: 'llm-d/llm-d', commit: 'a9cf07a77a3016db21ae87134e5745b3a2d45ba6' };
const source = path => `https://github.com/${REFERENCE_SOURCE.repository}/blob/${REFERENCE_SOURCE.commit}/${path}`;
const field = (key, label, group, type, output, hint, extra = {}) => ({ key, label, group, type, output, hint, ...extra });
export const PARAMETER_FIELDS = [
    field('replicas', 'Serving / Decode replicas', 'workers', 'integer', 'workload.spec.replicas', 'Desired instances of the serving or Decode role.', { min: 1 }),
    field('tp', 'Serving / Decode TP', 'workers', 'integer', '--tensor-parallel-size', 'Devices per serving or Decode instance.', { min: 1 }),
    field('prefillReplicas', 'Prefill replicas', 'workers', 'integer', 'prefill.spec.replicas', 'Used only with P/D enabled.', { min: 1 }),
    field('prefillTp', 'Prefill TP', 'workers', 'integer', 'prefill --tensor-parallel-size', 'Devices per Prefill instance.', { min: 1 }),
    field('maxModelLen', 'Context length', 'engine', 'integer', '--max-model-len', 'Tokens, including prompt and generated output.', { min: 1 }),
    field('maxNumSeqs', 'Concurrent sequences', 'engine', 'integer', '--max-num-seqs', 'Maximum sequences processed in an engine iteration.', { min: 1 }),
    field('maxNumBatchedTokens', 'Batch token budget', 'engine', 'integer', '--max-num-batched-tokens', 'Tokens per engine iteration; also affects Prefill calibration.', { min: 1 }),
    field('gpuMemoryUtilization', 'Engine memory fraction', 'engine', 'number', '--gpu-memory-utilization', 'Fraction of device memory reserved by the engine.', { min: 0, exclusiveMin: true, max: 1 }),
    field('blockSize', 'KV block size', 'engine', 'integer', '--block-size', 'Tokens per KV block; precise routing must use the same size.', { min: 1 }),
    field('prefixCaching', 'Prefix caching', 'engine', 'flag', '--enable-prefix-caching', 'Empty inherits the runtime. Emit the positive flag only; disabling varies by runtime version.'),
    field('chunkedPrefill', 'Chunked prefill', 'engine', 'flag', '--enable-chunked-prefill', 'Empty inherits the runtime; enabling emits the engine flag.'),
    field('dtype', 'Model compute dtype', 'engine', 'text', '--dtype', 'A dtype accepted by the selected engine image; model and hardware compatibility still apply.'),
    field('kvCacheDtype', 'KV cache dtype', 'engine', 'text', '--kv-cache-dtype', 'Changing precision affects block capacity and requires recalibration.'),
    field('eager', 'Eager execution', 'engine', 'flag', '--enforce-eager', 'Skip graph capture; may reduce startup time at the cost of steady-state performance.'),
    field('cacheCpuGiB', 'CPU cache capacity', 'cache', 'number', 'guideSettings.cacheCpuGiB', 'GiB, per selected CPU offload adapter.', { min: 0, exclusiveMin: true }),
    field('rdmaNicCount', 'RDMA NIC count', 'transfer', 'integer', 'guideSettings.rdmaNicCount', 'Only emitted for the vllm-rdma variant.', { min: 1 }),
    field('eppReplicas', 'EPP replicas', 'router', 'integer', 'router.epp.replicas', 'Precise token-load routing currently requires one replica.', { min: 1 }),
    field('eppVerbosity', 'EPP log verbosity', 'router', 'integer', 'router.epp.flags.v', 'Higher verbosity increases logging overhead.', { min: 0 }),
    field('eppCpu', 'EPP CPU request', 'router', 'text', 'router.epp.resources.requests.cpu', 'Kubernetes CPU quantity, for example 500m.'),
    field('eppMemory', 'EPP memory request', 'router', 'text', 'router.epp.resources.requests.memory', 'Kubernetes memory quantity, for example 2Gi.'),
    field('eppMemoryLimit', 'EPP memory limit', 'router', 'text', 'router.epp.resources.limits.memory', 'Kubernetes memory quantity.'),
    field('failureMode', 'Endpoint-picker failure mode', 'router', 'select', 'router.inferencePool.failureMode', 'Behavior when endpoint selection fails.', { options: ['FailOpen', 'FailClose'] }),
    field('serverProtocol', 'Model-server protocol', 'router', 'select', 'router.modelServers.protocol', 'Must match the selected runtime endpoint.', { options: ['http', 'grpc'] }),
    field('proxyCpu', 'Proxy CPU request', 'router', 'text', 'router.proxy.resources.requests.cpu', 'Kubernetes CPU quantity.'),
    field('proxyMemory', 'Proxy memory request', 'router', 'text', 'router.proxy.resources.requests.memory', 'Kubernetes memory quantity.'),
    field('proxyMemoryLimit', 'Proxy memory limit', 'router', 'text', 'router.proxy.resources.limits.memory', 'Kubernetes memory quantity.'),
    field('tracingEnabled', 'Router tracing', 'tracing', 'select', 'router.tracing.enabled', 'Requires an existing reachable collector.', { options: ['true', 'false'] }),
    field('otelEndpoint', 'OTLP exporter endpoint', 'tracing', 'text', 'router.tracing.otelExporterEndpoint', 'Collector URL; this does not deploy a collector.'),
    field('sampler', 'Trace sampler', 'tracing', 'select', 'router.tracing.sampling.sampler', 'Sampler supported by the router OpenTelemetry SDK.', { options: ['parentbased_traceidratio', 'traceidratio', 'always_on', 'always_off'] }),
    field('samplerArg', 'Trace sampling ratio', 'tracing', 'number', 'router.tracing.sampling.samplerArg', 'A fraction from 0 to 1; serialized as the chart string value.', { min: 0, max: 1 }),
].map(item => ({ ...item, source: source(item.group === 'router' || item.group === 'tracing' ? 'guides/recipes/router/base.values.yaml' : 'guides/README.md') }));

export const PARAMETER_SECTIONS = [
    { id: 'core', label: 'Core settings', order: 10, defaultOpen: true },
    { id: 'tuning', label: 'Performance tuning', order: 20, defaultOpen: true },
    { id: 'router', label: 'Routing & plugins', order: 25, defaultOpen: true },
    { id: 'resources', label: 'Resources & scaling', order: 30, defaultOpen: false },
    { id: 'advanced', label: 'Environment & advanced', order: 40, defaultOpen: false },
];

export const SECTION_ORDER = Object.fromEntries(PARAMETER_SECTIONS.map(item => [item.label, item.order]));
export const SECTION_DEFAULT_OPEN = Object.fromEntries(PARAMETER_SECTIONS.map(item => [item.label, item.defaultOpen]));

/** Only multi-role compute/disaggregation nodes benefit from a Prefill/Decode role filter. */
export const ROLE_SPLIT_ENTITIES = new Set(['transfer', 'parallel', 'wide-ep', 'kv-transport', 'pods']);

/**
 * Curated engine CLI flag metadata for semantic grouping, ordering, typed controls,
 * structured JSON editing, and quick-add suggestions across all optimization points.
 */
export const ENGINE_PARAMETER_SCHEMA = {
    '--tensor-parallel-size': {
        label: 'Tensor parallel size (TP)', category: 'core', order: 10, inputType: 'integer', min: 1, step: 1,
        defaultValue: '1', hint: 'Number of accelerators used to shard a single model replica.',
    },
    '--pipeline-parallel-size': {
        label: 'Pipeline parallel size (PP)', category: 'core', order: 12, inputType: 'integer', min: 1, step: 1,
        defaultValue: '1', hint: 'Number of pipeline stages across layers.',
    },
    '--data-parallel-size': {
        label: 'Data parallel size (DP)', category: 'core', order: 14, inputType: 'integer', min: 1, step: 1,
        defaultValue: '1', hint: 'Number of data-parallel ranks sharing the serving group.',
    },
    '--dp-size': {
        label: 'Data parallel size (DP)', category: 'core', order: 14, inputType: 'integer', min: 1, step: 1,
        defaultValue: '1', hint: 'Number of data-parallel ranks (SGLang).',
    },
    '--prefill-context-parallel-size': {
        label: 'Prefill context parallel size', category: 'core', order: 15, inputType: 'integer', min: 1, step: 1,
        defaultValue: '1', hint: 'Context parallelism degree for long-prompt prefill.',
    },
    '--max-model-len': {
        label: 'Context length', category: 'core', order: 20, inputType: 'integer', min: 128, step: 256, unit: 'tokens',
        defaultValue: '8192', hint: 'Maximum total sequence length (prompt + generated output).',
    },
    '--gpu-memory-utilization': {
        label: 'Accelerator memory fraction', category: 'core', order: 25, inputType: 'number', min: 0.1, max: 0.99, step: 0.05,
        defaultValue: '0.9', hint: 'Fraction of accelerator memory reserved for weights and KV cache (0.1–0.99).',
    },
    '--enable-prefix-caching': {
        label: 'Prefix caching', category: 'core', order: 30, inputType: 'boolean', flagToggle: true, positiveFlag: '--enable-prefix-caching', negativeFlag: '--no-enable-prefix-caching',
        defaultValue: 'true', hint: 'Reuse KV blocks for shared prompt prefixes.',
    },
    '--no-enable-prefix-caching': {
        label: 'Prefix caching', category: 'core', order: 30, inputType: 'boolean', flagToggle: true, positiveFlag: '--enable-prefix-caching', negativeFlag: '--no-enable-prefix-caching',
        defaultValue: 'false', hint: 'Reuse KV blocks for shared prompt prefixes.',
    },
    '--enable-chunked-prefill': {
        label: 'Chunked prefill', category: 'core', order: 32, inputType: 'boolean', flagToggle: true, positiveFlag: '--enable-chunked-prefill', negativeFlag: '--no-enable-chunked-prefill',
        defaultValue: 'true', hint: 'Split long prompts into token-budgeted chunks interleaved with decode.',
    },
    '--no-enable-chunked-prefill': {
        label: 'Chunked prefill', category: 'core', order: 32, inputType: 'boolean', flagToggle: true, positiveFlag: '--enable-chunked-prefill', negativeFlag: '--no-enable-chunked-prefill',
        defaultValue: 'false', hint: 'Split long prompts into token-budgeted chunks interleaved with decode.',
    },
    '--block-size': {
        label: 'KV block size', category: 'core', order: 35, inputType: 'integer', min: 1, step: 16, unit: 'tokens',
        suggestions: ['16', '32', '64', '128', '512', '4096'],
        defaultValue: '16', hint: 'Tokens per KV cache block. Must stay identical across prefill, decode, and EPP blockSizeTokens.',
    },
    '--page-size': {
        label: 'KV page size', category: 'core', order: 35, inputType: 'integer', min: 1, step: 16, unit: 'tokens',
        suggestions: ['16', '32', '64', '128'],
        defaultValue: '16', hint: 'Tokens per KV page (SGLang). Must match EPP blockSizeTokens.',
    },
    '--kv-cache-dtype': {
        label: 'KV cache precision', category: 'core', order: 38, inputType: 'text', suggestions: ['auto', 'fp8', 'fp8_e5m2', 'fp8_e4m3', 'bfloat16', 'float16'],
        defaultValue: 'auto', hint: 'Data type for KV cache storage; FP8 increases KV capacity.',
    },
    '--max-num-batched-tokens': {
        label: 'Batch token budget', category: 'tuning', order: 40, inputType: 'integer', min: 128, step: 256, unit: 'tokens',
        defaultValue: '8192', hint: 'Maximum tokens processed in a single engine iteration.',
    },
    '--max-num-seqs': {
        label: 'Max concurrent sequences', category: 'tuning', order: 45, inputType: 'integer', min: 1, step: 8,
        defaultValue: '256', hint: 'Maximum active sequences scheduled per iteration.',
    },
    '--dtype': {
        label: 'Model compute dtype', category: 'tuning', order: 50, inputType: 'select', options: ['auto', 'bfloat16', 'float16', 'float32'],
        defaultValue: 'auto', hint: 'Weight and activation precision accepted by the runtime.',
    },
    '--quantization': {
        label: 'Quantization method', category: 'core', order: 52, inputType: 'text', suggestions: ['fp8', 'awq', 'gptq', 'bitsandbytes', 'compressed-tensors', 'modelopt', 'experts_int8'],
        defaultValue: 'fp8', hint: 'Weight/activation quantization scheme supported by the model checkpoint.',
    },
    '--enforce-eager': {
        label: 'Eager execution', category: 'tuning', order: 55, inputType: 'boolean', flagToggle: true, positiveFlag: '--enforce-eager',
        defaultValue: 'true', hint: 'Skip CUDA/XPU graph capture for faster startup at the cost of steady-state latency.',
    },
    '--enable-expert-parallel': {
        label: 'Expert parallelism', category: 'core', order: 16, inputType: 'boolean', flagToggle: true, positiveFlag: '--enable-expert-parallel',
        defaultValue: 'true', hint: 'Distribute MoE experts across parallel ranks.',
    },
    '--all2all-backend': {
        label: 'All-to-all backend', category: 'core', order: 18, inputType: 'text', suggestions: ['pplx', 'deepep_high_throughput', 'deepep_low_latency', 'naive', 'allgather_reducescatter'],
        defaultValue: 'deepep_high_throughput', hint: 'Collective transport backend for expert-parallel token dispatch.',
    },
    '--moe-a2a-backend': {
        label: 'MoE A2A backend', category: 'core', order: 18, inputType: 'text', suggestions: ['deepep', 'mooncake', 'mori'],
        defaultValue: 'deepep', hint: 'MoE all-to-all communication backend (SGLang).',
    },
    '--distributed-executor-backend': {
        label: 'Distributed executor', category: 'tuning', order: 60, inputType: 'select', options: ['mp', 'ray', 'uni', 'external_launcher'],
        defaultValue: 'mp', hint: 'Process launcher for multi-device or multi-node execution.',
    },
    '--kv-transfer-config': {
        label: 'KV transfer configuration', category: 'core', order: 15, inputType: 'json',
        defaultValue: '{"kv_connector":"NixlConnector","kv_role":"kv_both"}',
        hint: 'Connector, role, and buffer settings for KV transfer or offloading.',
        jsonFields: [
            { key: 'kv_connector', label: 'KV connector', inputType: 'text', suggestions: ['NixlConnector', 'LMCacheConnectorV1', 'OffloadingConnector', 'MooncakeConnector', 'MoRIIOConnector', 'MultiConnector'] },
            { key: 'kv_role', label: 'KV role', inputType: 'select', options: ['kv_both', 'kv_producer', 'kv_consumer'] },
            { key: 'kv_rank', label: 'KV rank', inputType: 'integer', min: 0 },
            { key: 'kv_parallel_size', label: 'KV parallel size', inputType: 'integer', min: 1 },
            { key: 'kv_buffer_size', label: 'KV buffer size (bytes)', inputType: 'number', min: 0 },
            { key: 'kv_port', label: 'KV port', inputType: 'text' },
        ],
    },
    '--kv-events-config': {
        label: 'KV events configuration', category: 'tuning', order: 36, inputType: 'json',
        defaultValue: '{"enable_kv_cache_events":true,"publisher":"zmq"}',
        hint: 'ZMQ publisher settings for real-time KV cache block events.',
        jsonFields: [
            { key: 'enable_kv_cache_events', label: 'Enable KV cache events', inputType: 'boolean' },
            { key: 'publisher', label: 'Publisher', inputType: 'select', options: ['zmq', 'null'] },
            { key: 'endpoint', label: 'Endpoint', inputType: 'text' },
            { key: 'replay_endpoint', label: 'Replay endpoint', inputType: 'text' },
            { key: 'topic', label: 'Topic prefix', inputType: 'text' },
        ],
    },
    '--speculative-config': {
        label: 'Speculative decoding config', category: 'core', order: 15, inputType: 'json',
        defaultValue: '{"method":"ngram","num_speculative_tokens":3,"prompt_lookup_max":4}',
        hint: 'Draft method, draft model, and speculative token count.',
        jsonFields: [
            { key: 'method', label: 'Method', inputType: 'text', suggestions: ['mtp', 'eagle3', 'eagle', 'ngram', 'draft_model', 'medusa'] },
            { key: 'model', label: 'Draft model', inputType: 'text' },
            { key: 'num_speculative_tokens', label: 'Speculative tokens', inputType: 'integer', min: 1, max: 16 },
            { key: 'prompt_lookup_max', label: 'N-gram max match', inputType: 'integer', min: 1 },
            { key: 'prompt_lookup_min', label: 'N-gram min match', inputType: 'integer', min: 1 },
        ],
    },
    '--enable-hierarchical-cache': {
        label: 'Hierarchical KV cache', category: 'core', order: 28, inputType: 'boolean', flagToggle: true, positiveFlag: '--enable-hierarchical-cache',
        defaultValue: 'true', hint: 'Enable host-memory hierarchical KV cache tiering (SGLang).',
    },
    '--hicache-size': {
        label: 'Host KV cache size', category: 'core', order: 29, inputType: 'number', min: 1, unit: 'GiB',
        defaultValue: '32', hint: 'Host RAM budget reserved for hierarchical KV cache.',
    },
    '--cpu-offload-gb': {
        label: 'CPU weight offload', category: 'tuning', order: 65, inputType: 'number', min: 0, unit: 'GiB',
        defaultValue: '0', hint: 'Host memory reserved for offloading model weights per GPU.',
    },
    '--swap-space': {
        label: 'CPU swap space', category: 'tuning', order: 66, inputType: 'number', min: 0, unit: 'GiB',
        defaultValue: '4', hint: 'CPU swap space per GPU for preempted KV blocks.',
    },
    '--enable-lora': {
        label: 'Enable LoRA adapters', category: 'core', order: 20, inputType: 'boolean', flagToggle: true, positiveFlag: '--enable-lora',
        defaultValue: 'true', hint: 'Allow dynamically serving LoRA adapters on this engine.',
    },
    '--max-loras': {
        label: 'Max active LoRAs', category: 'tuning', order: 24, inputType: 'integer', min: 1,
        defaultValue: '4', hint: 'Maximum LoRA adapters resident in memory simultaneously.',
    },
    '--max-lora-rank': {
        label: 'Max LoRA rank', category: 'tuning', order: 26, inputType: 'select', options: ['8', '16', '32', '64', '128', '256'],
        defaultValue: '16', hint: 'Maximum supported LoRA adapter rank.',
    },
    '--limit-mm-per-prompt': {
        label: 'Multimodal items per prompt', category: 'core', order: 20, inputType: 'text',
        defaultValue: 'image=4', hint: 'Maximum media inputs allowed per request (for example image=4,video=1).',
    },
    '--mm-processor-kwargs': {
        label: 'Multimodal processor kwargs', category: 'tuning', order: 25, inputType: 'json',
        defaultValue: '{}', hint: 'JSON kwargs forwarded to the multimodal input processor.',
    },
};

export const ENV_PARAMETER_SCHEMA = {
    UCX_TLS: { label: 'UCX transports', category: 'advanced', order: 10, defaultValue: 'rc,ud,sm,self', hint: 'Comma-separated UCX transport layers used for RDMA/KV transfer.' },
    VLLM_NIXL_SIDE_CHANNEL_PORT: { label: 'NIXL side-channel port', category: 'advanced', order: 12, inputType: 'integer', min: 1024, max: 65535, defaultValue: '5557', hint: 'Base port for NIXL KV handshake side channel.' },
    VLLM_MOONCAKE_ABORT_REQUEST_TIMEOUT: { label: 'Mooncake abort timeout', category: 'advanced', order: 14, inputType: 'integer', min: 5, unit: 's', defaultValue: '60', hint: 'Seconds prefill holds KV blocks before aborting unconsumed transfers.' },
    LMCACHE_CHUNK_SIZE: { label: 'LMCache chunk size', category: 'advanced', order: 20, inputType: 'integer', min: 16, defaultValue: '256', hint: 'Tokens per KV chunk in LMCache.' },
    LMCACHE_LOCAL_CPU: { label: 'LMCache local CPU tier', category: 'advanced', order: 22, inputType: 'boolean', defaultValue: 'true', hint: 'Enable host RAM caching in LMCache.' },
    LMCACHE_MAX_LOCAL_CPU_SIZE: { label: 'LMCache max CPU RAM', category: 'advanced', order: 24, inputType: 'number', min: 1, unit: 'GiB', defaultValue: '16', hint: 'Maximum host RAM allocated to LMCache.' },
    LMCACHE_LOCAL_DISK: { label: 'LMCache disk path', category: 'advanced', order: 26, defaultValue: '/tmp/lmcache', hint: 'Local filesystem path for L2 disk KV offloading.' },
    LMCACHE_MAX_LOCAL_DISK_SIZE: { label: 'LMCache max disk size', category: 'advanced', order: 28, inputType: 'number', min: 1, unit: 'GiB', defaultValue: '64', hint: 'Maximum disk capacity allocated to LMCache.' },
    VLLM_ATTENTION_BACKEND: { label: 'Attention backend', category: 'advanced', order: 30, inputType: 'text', suggestions: ['FLASH_ATTN', 'FLASHINFER', 'XFORMERS', 'TRITON_ATTN'], defaultValue: 'FLASH_ATTN', hint: 'Override the engine attention kernel implementation.' },
    VLLM_USE_V1: { label: 'vLLM V1 engine', category: 'advanced', order: 32, inputType: 'select', options: ['1', '0'], defaultValue: '1', hint: 'Toggle the vLLM V1 engine architecture.' },
    NCCL_DEBUG: { label: 'NCCL debug level', category: 'advanced', order: 40, inputType: 'select', options: ['WARN', 'INFO', 'TRACE'], defaultValue: 'WARN', hint: 'Verbosity for distributed collective diagnostics.' },
};

export const ROUTER_PARAMETER_SCHEMA = {
    blockSizeTokens: { order: 10, inputType: 'integer', min: 1, options: undefined, unit: 'tokens' },
    speculativeIndexing: { order: 15, inputType: 'boolean' },
    affinityThreshold: { order: 12, inputType: 'number', min: 0, max: 1, step: 0.05 },
    queueThresholdTokens: { order: 10, inputType: 'integer', min: 1, step: 1024, unit: 'tokens' },
    addEstimatedOutputTokens: { order: 20, inputType: 'boolean' },
    maxEstimatedOutputTokens: { order: 25, inputType: 'integer', min: 0, unit: 'tokens' },
    peakPrefillThroughput: { order: 20, inputType: 'number', min: 1, unit: 'tok/s' },
    concurrency: { order: 25, inputType: 'integer', min: 1 },
    maxPrefixTokensToMatch: { order: 28, inputType: 'integer', min: 1, unit: 'tokens' },
    ttftSource: { order: 10, inputType: 'text' },
    maxTTFTPenaltyMs: { order: 15, inputType: 'number', min: 0, unit: 'ms' },
    ttftWeight: { order: 20, inputType: 'number', min: 0, step: 0.1 },
    tpotWeight: { order: 25, inputType: 'number', min: 0, step: 0.1 },
    weight: { order: 30, inputType: 'number', min: 0, step: 0.5 },
    enabled: { order: 10, inputType: 'boolean' },
    otelExporterEndpoint: { order: 15, inputType: 'text' },
    sampler: { order: 20, inputType: 'select', options: ['parentbased_traceidratio', 'traceidratio', 'always_on', 'always_off'] },
    samplerArg: { order: 25, inputType: 'number', min: 0, max: 1, step: 0.05 },
    failureMode: { order: 40, inputType: 'select', options: ['FailOpen', 'FailClose'] },
    protocol: { order: 45, inputType: 'select', options: ['http', 'grpc'] },
};

/** Per-optimization-point recommended parameters for quick-add and core emphasis. */
export const CAPABILITY_PROFILES = {
    parallel: {
        suggestedFlags: ['--tensor-parallel-size', '--max-model-len', '--gpu-memory-utilization', '--max-num-seqs', '--max-num-batched-tokens', '--dtype', '--kv-cache-dtype', '--enforce-eager', '--block-size'],
        suggestedEnvs: ['VLLM_ATTENTION_BACKEND', 'VLLM_USE_V1', 'NCCL_DEBUG'],
    },
    prefix: {
        suggestedFlags: ['--block-size', '--kv-cache-dtype'],
        suggestedEnvs: [],
    },
    chunked: {
        suggestedFlags: ['--max-num-batched-tokens', '--max-num-seqs'],
        suggestedEnvs: [],
    },
    transfer: {
        suggestedFlags: ['--kv-transfer-config', '--distributed-executor-backend'],
        suggestedEnvs: ['UCX_TLS', 'VLLM_NIXL_SIDE_CHANNEL_PORT', 'VLLM_MOONCAKE_ABORT_REQUEST_TIMEOUT'],
    },
    'kv-transport': {
        suggestedFlags: ['--kv-transfer-config'],
        suggestedEnvs: ['UCX_TLS', 'VLLM_NIXL_SIDE_CHANNEL_PORT', 'VLLM_MOONCAKE_ABORT_REQUEST_TIMEOUT'],
    },
    cache: {
        suggestedFlags: ['--kv-transfer-config', '--block-size', '--kv-cache-dtype', '--enable-hierarchical-cache', '--hicache-size', '--swap-space'],
        suggestedEnvs: ['LMCACHE_CHUNK_SIZE', 'LMCACHE_LOCAL_CPU', 'LMCACHE_MAX_LOCAL_CPU_SIZE'],
    },
    'disk-cache': {
        suggestedFlags: ['--kv-transfer-config', '--block-size'],
        suggestedEnvs: ['LMCACHE_LOCAL_DISK', 'LMCACHE_MAX_LOCAL_DISK_SIZE', 'LMCACHE_CHUNK_SIZE'],
    },
    'p2p-cache': {
        suggestedFlags: ['--kv-transfer-config', '--block-size'],
        suggestedEnvs: ['LMCACHE_CHUNK_SIZE', 'UCX_TLS'],
    },
    'cache-implementation': {
        suggestedFlags: ['--kv-transfer-config', '--enable-hierarchical-cache', '--hicache-size'],
        suggestedEnvs: ['LMCACHE_CHUNK_SIZE', 'LMCACHE_LOCAL_CPU', 'LMCACHE_MAX_LOCAL_CPU_SIZE'],
    },
    'kv-precision': {
        suggestedFlags: ['--kv-cache-dtype', '--block-size'],
        suggestedEnvs: [],
    },
    speculation: {
        suggestedFlags: ['--speculative-config'],
        suggestedEnvs: [],
    },
    'wide-ep': {
        suggestedFlags: ['--enable-expert-parallel', '--data-parallel-size', '--all2all-backend', '--tensor-parallel-size'],
        suggestedEnvs: ['NCCL_DEBUG'],
    },
    'data-parallel': {
        suggestedFlags: ['--data-parallel-size', '--dp-size'],
        suggestedEnvs: ['NCCL_DEBUG'],
    },
    'context-parallel': {
        suggestedFlags: ['--prefill-context-parallel-size'],
        suggestedEnvs: [],
    },
    'pipeline-parallel': {
        suggestedFlags: ['--pipeline-parallel-size', '--distributed-executor-backend'],
        suggestedEnvs: [],
    },
    'expert-transport': {
        suggestedFlags: ['--all2all-backend', '--moe-a2a-backend'],
        suggestedEnvs: ['NCCL_DEBUG'],
    },
    quantization: {
        suggestedFlags: ['--quantization', '--dtype', '--kv-cache-dtype'],
        suggestedEnvs: [],
    },
    payload: {
        suggestedFlags: ['--limit-mm-per-prompt', '--mm-processor-kwargs'],
        suggestedEnvs: [],
    },
    'encode-split': {
        suggestedFlags: ['--limit-mm-per-prompt', '--mm-processor-kwargs', '--kv-transfer-config'],
        suggestedEnvs: [],
    },
    prefill: {
        suggestedFlags: ['--max-num-batched-tokens', '--max-num-seqs', '--enable-prefix-caching', '--enable-chunked-prefill', '--block-size'],
        suggestedEnvs: ['UCX_TLS', 'VLLM_ATTENTION_BACKEND'],
    },
    decode: {
        suggestedFlags: ['--max-model-len', '--gpu-memory-utilization', '--max-num-seqs', '--kv-cache-dtype', '--enforce-eager'],
        suggestedEnvs: ['UCX_TLS', 'VLLM_ATTENTION_BACKEND'],
    },
    'serving-worker': {
        suggestedFlags: ['--max-model-len', '--gpu-memory-utilization', '--max-num-seqs', '--max-num-batched-tokens', '--dtype', '--kv-cache-dtype', '--enforce-eager'],
        suggestedEnvs: ['VLLM_ATTENTION_BACKEND', 'VLLM_USE_V1'],
    },
    pods: {
        suggestedFlags: ['--max-model-len', '--gpu-memory-utilization', '--max-num-seqs', '--enforce-eager'],
        suggestedEnvs: ['VLLM_ATTENTION_BACKEND', 'NCCL_DEBUG'],
    },
};

export function capabilityEnabled(item, draft) {
    if (item.id === 'transfer') return draft.pd;
    if (item.id === 'index') return draft.precise;
    if (item.id === 'cache') return draft.cache !== 'none';
    if (item.id === 'tracing') return draft.tracingEnabled === 'true';
    if (item.id === 'prefix') return draft.prefixCaching === 'enabled';
    if (item.id === 'chunked') return draft.chunkedPrefill === 'enabled';
    return item.id === 'parallel';
}
