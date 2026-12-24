// Resolve the entire selection so either click order produces the same topology.
export function wideEpSelection(ids, capabilities) {
    const selected = new Set(ids);
    const donors = ['pd-disaggregation', 'precise-prefix-cache-routing', 'tiered-prefix-cache'];
    const unsupported = [...selected].some(id => id !== 'wide-ep' && !donors.includes(id));
    let error = '';
    if (unsupported) error = 'Use a separate configuration to compare this Guide with Wide-EP.';
    else if (!capabilities) error = 'Wide-EP compatibility has not been verified for this source.';
    else error = donors.filter(id => selected.has(id)).map(id => capabilities.blocked?.[id]).find(Boolean) || '';
    return {
        error,
        precisePrefixRouting: selected.has('precise-prefix-cache-routing'),
        nativeCpuCacheEnabled: selected.has('tiered-prefix-cache'),
    };
}

export function evaluationCapability(provider) {
    return provider?.evaluation || {};
}

export function defaultGuideVariant(provider, modelServer) {
    const variants = provider?.variants?.length ? provider.variants : modelServer?.variants || [];
    const preferred = evaluationCapability(provider).default_variant;
    if (preferred && variants.includes(preferred)) return preferred;
    return variants[0] === "." ? "" : variants[0] || "";
}

export function requiredBaselineTypes(provider) {
    return [...new Set(evaluationCapability(provider).required_baselines || [])];
}

export function applyRecommendedWorkload(current, provider) {
    const base = current && typeof current === "object" ? current : {};
    const recommended = evaluationCapability(provider).recommended_workload || {};
    return {
        ...base,
        matrix: recommended.kind === "matrix" ? recommended.matrix || base.matrix || [] : [],
        concurrency_stages: recommended.kind === "matrix"
            ? recommended.concurrency_stages || base.concurrency_stages || []
            : [],
        shared_prefix: recommended.kind === "shared-prefix"
            ? recommended.shared_prefix || base.shared_prefix || null
            : null,
        workload_yaml: null,
        ...(recommended.headers || base.headers ? { headers: recommended.headers || null } : {}),
    };
}

export function benchmarkWorkloadMode(benchmark) {
    if (benchmark?.dataset_source) return "dataset";
    if (benchmark?.shared_prefix) return "shared-prefix";
    if (benchmark?.matrix?.length) return "matrix";
    if (benchmark?.workload_yaml) return "yaml";
    return "profile";
}

export function configurationSummary(artifact, provider) {
    const configuration = artifact?.deployable_configuration || {};
    const content = configuration.content || {};
    const serving = content.decode || content.serving || {};
    const prefill = content.prefill || {};
    const dpByRole = configuration.provenance?.data_parallel_size_by_role;
    const dp = dpByRole?.decode ?? dpByRole?.serving;
    const variant = content.guideVariant || content.officialGuide?.source?.variant || "";
    return {
        guide: [provider?.label || configuration.provider_ref || configuration.type || "Configuration",
            content.guideSettings?.predictedLatencyMode === 'slo-aware' && 'SLO-aware',
            configuration.provider_ref === 'wide-ep' && prefill.replicaCount != null && 'P/D disaggregation',
            content.guideComposition?.precisePrefixRouting && 'Precise prefix-cache routing',
            content.guideComposition?.nativeCpuCacheGiB && `CPU KV cache (${content.guideComposition.nativeCpuCacheGiB} GiB/${configuration.provider_ref === "wide-ep" ? "pod" : "replica"})`,
        ].filter(Boolean).join(' + '),
        model: content.model?.name || "Unknown model",
        topology: prefill.replicaCount != null
            ? `${prefill.replicaCount}P×TP${prefill.tensorParallelSize ?? "—"} / ${serving.replicaCount ?? "—"}D×TP${serving.tensorParallelSize ?? "—"}`
            : `${serving.replicaCount ?? "—"} replica · TP${serving.tensorParallelSize ?? "—"}${dp ? ` · DP${dp}` : ""}`,
        candidate: provider?.variant_labels?.[variant] || (variant === "." ? "Default Guide topology" : variant) || "Default Guide topology",
        experimentVariable: evaluationCapability(provider).experiment_variable || "deployment configuration",
    };
}

// Preserve complete source paths, including variants under sibling runtimes.
export function guideVariantOptions(modelServers = [], modelServer = '') {
    const options = [];
    for (const server of modelServers) {
        if (server.id !== modelServer && !server.id.startsWith(`${modelServer}-`)) continue;
        for (const variant of server.variants || []) {
            const value = server.id === modelServer ? variant : variant === '.' ? server.id : `${server.id}/${variant}`;
            options.push({ value, label: variant === '.' ? `Default (${server.id})` : server.id === modelServer ? variant : `${server.id} / ${variant}` });
        }
    }
    return options;
}

export function selectedGuideVariant(options, current = '', { preferRdma = false } = {}) {
    if (preferRdma) {
        const rdma = options.find(option => /(?:^|[/-])rdma(?:$|[/-])/.test(option.value));
        if (rdma) return rdma.value;
    }
    if (options.some(option => option.value === current)) return current;
    return options.find(option => option.value === '.')?.value
        || options.find(option => option.value === 'base')?.value || options[0]?.value || '';
}
