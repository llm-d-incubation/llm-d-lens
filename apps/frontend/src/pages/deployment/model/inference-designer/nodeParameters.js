import yaml from 'js-yaml';
import {
    CAPABILITY_PROFILES,
    ENGINE_PARAMETER_SCHEMA,
    ENV_PARAMETER_SCHEMA,
    PARAMETER_FIELDS,
    ROUTER_PARAMETER_SCHEMA,
    SECTION_ORDER,
} from './capabilityCatalog.js';
import { findModelServerTargets, sourceParameterLeaves } from './sourceParameters.js';

const at = (root, path) => path.reduce((value, key) => value?.[key], root);
const label = value => String(value).replace(/^--/, '').replace(/[-_]/g, ' ').replace(/([a-z])([A-Z])/g, '$1 $2').replace(/([A-Z]+)([A-Z][a-z])/g, '$1 $2').replace(/\b(ttft|tpot|kv|epp)\b/gi, word => word.toUpperCase()).replace(/^./, char => char.toUpperCase());
const CATEGORY_SECTION = {
    core: 'Core settings',
    tuning: 'Performance tuning',
    router: 'Routing & plugins',
    resources: 'Resources & scaling',
    advanced: 'Environment & advanced',
};
const ROLE_RANK = { '': 0, prefill: 1, decode: 2 };
const PROTECTED_REMOVAL_FLAGS = new Set(['--model', '--served-model-name', '--tokenizer', '--host', '--port', '--tensor-parallel-size']);

function sortFields(fields) {
    return [...fields].sort((a, b) => {
        const secA = SECTION_ORDER[a.section] ?? 25;
        const secB = SECTION_ORDER[b.section] ?? 25;
        if (secA !== secB) return secA - secB;
        const ordA = a.order ?? 100;
        const ordB = b.order ?? 100;
        if (ordA !== ordB) return ordA - ordB;
        const roleA = ROLE_RANK[a.role || ''] ?? 3;
        const roleB = ROLE_RANK[b.role || ''] ?? 3;
        if (roleA !== roleB) return roleA - roleB;
        return String(a.title || '').localeCompare(String(b.title || ''));
    });
}
const routerHints = {
    affinityThreshold: 'Minimum prefix-cache affinity used by this filter to retain an endpoint.',
    maxTTFTPenaltyMs: 'Maximum additional time to first token allowed for cache affinity, in milliseconds.',
    ttftSource: 'Prediction source used for time-to-first-token decisions; keep a source supported by this plugin.',
    ttftWeight: 'Relative importance of predicted time to first token in the latency score.',
    tpotWeight: 'Relative importance of predicted time per output token in the latency score.',
    maxPrefixTokensToMatch: 'Maximum prefix tokens examined during cache matching. Larger limits increase matching work.',
    blockSizeTokens: 'Tokens per KV cache block; must match the model server --block-size (vLLM) or --page-size (SGLang).',
    speculativeIndexing: 'Briefly index predicted prefix blocks before formal KV events arrive.',
    enableMetrics: 'Expose KV block index metrics from the Endpoint Picker.',
    topicFilter: 'ZMQ topic prefix subscribed from model server pods (default kv@).',
    concurrency: 'Worker concurrency for processing incoming KV events.',
    discoverPods: 'Dynamically discover model server pods and subscribe to their KV events.',
    socketPort: 'Real-time KV event ZMQ port on model server pods (default 5556).',
    replaySocketPort: 'Replay ZMQ port for catching up missed vLLM KV events (default 5559).',
    peakPrefillThroughput: 'Prefill throughput ceiling (tokens/s) used to detect overloaded cached pods and spill traffic.',
    prefixMatchInfoProducerName: 'Producer plugin supplying prefix match info (precise-prefix-cache-producer).',
    attemptTimeout: 'Per-attempt render timeout before retrying another ready pod.',
    queueThresholdTokens: 'Maximum in-flight tokens used for score normalization (default 4,194,304). Endpoints at or above this threshold receive score 0.0.',
    addEstimatedOutputTokens: 'Include estimated output tokens alongside prompt tokens in in-flight load accounting (default false).',
    maxEstimatedOutputTokens: 'Cap on estimated output tokens per request when addEstimatedOutputTokens is enabled.',
};
const routerScopes = {
    affinity: /prefix|affinity/i, 'load-routing': /token-load|inflight|token-producer/i,
    latency: /latency|predict/i, index: /prefix|cache|kv|token/i,
    'flow-control': /flow|queue|admission/i, coordinator: /coordinator|pipeline/i,
    'turn-priority': /fairness|priority|ordering|identity/i, 'cpu-affinity': /prefix|cache|lru/i,
    tracing: /trac|otel|sampl/i, 'multi-model': /model|adapter|lora/i,
};
const engineScopes = {
    parallel: /tensor|pipeline|data-parallel|expert|max-num|max-model|memory-utilization|dtype|block-size|enforce-eager|vllm_attention_backend|vllm_use_v1|nccl_debug/i,
    prefix: /prefix|block-size|kv-cache-dtype/i,
    chunked: /chunked|max-num-batched|max-num-seqs|prefill/i,
    transfer: /kv-transfer|kv-connector|tensor|pipeline|data-parallel|distributed|nixl|ucx|mooncake/i,
    cache: /cache|offload|kv-transfer|kv-connector|lmcache|mooncake|block-size|swap-space/i,
    'disk-cache': /cache|offload|kv-transfer|lmcache|mooncake|disk|storage|block-size/i,
    'p2p-cache': /cache|offload|kv-transfer|lmcache|mooncake|block-size|ucx/i,
    index: /kv-events|block-size|prefix|zmq/i,
    speculation: /speculat|draft|mtp/i,
    'wide-ep': /expert|data-parallel|tensor|pipeline|distributed|all2all|a2a|deepep|nccl_debug/i,
    payload: /multimodal|mm-|encoder|media/i,
    'encode-split': /multimodal|mm-|encoder|media|kv-transfer/i,
    'data-parallel': /data-parallel|dp-size|nccl_debug/i,
    'context-parallel': /prefill-context-parallel/i,
    'pipeline-parallel': /pipeline-parallel|distributed-executor-backend/i,
    'kv-precision': /kv-cache-dtype|block-size/i,
    quantization: /quantiz|dtype/i,
    'kv-transport': /kv-transfer|kv-connector|nixl|ucx|mori|tpu|mooncake/i,
    'expert-transport': /all2all|a2a|deepep|mori|nvshmem|nccl_debug/i,
    'cache-implementation': /cache|offload|kv-transfer|lmcache|mooncake/i,
    'shared-cache': /cache|offload|kv-transfer|storage|ceph/i,
};
export function nodeResourceKinds(entity) {
    if (routerScopes[entity?.id] && entity.id !== 'index') return ['values'];
    if (['request', 'routing', 'epp', 'service'].includes(entity?.id)) return ['values'];
    if (engineScopes[entity?.id] && entity.id !== 'index') return ['kustomize', 'resource', 'chart'];
    return null;
}
const accepts = (entity, key) => {
    if (/model$|served-model|tokenizer$|hf[_-]token|password|secret|credential/i.test(key)) return false;
    if (engineScopes[entity?.id]) return engineScopes[entity.id].test(key);
    if (routerScopes[entity?.id]) return false;
    return true;
};
const describeFlag = flag => PARAMETER_FIELDS.find(field => field.output.match(/--[\w-]+/)?.[0] === flag);
function argumentField(leaf, flag, value, encode, context, options = {}) {
    const { readOnly = false, role = '', target = null, flagToggle = false, removable = false } = options;
    const spec = describeFlag(flag);
    const schema = ENGINE_PARAMETER_SCHEMA[flag];
    const resolvedRole = role || /^(prefill|decode)(?: \/|$)/.exec(context || '')?.[1] || '';
    const baseTitle = spec?.label || schema?.label || label(flag);
    const roleTitle = resolvedRole ? `${label(resolvedRole)} ${baseTitle.replace(/^(?:Serving \/ Decode|Prefill|Decode)\s*/, '')}` : baseTitle;
    const category = schema?.category || (flagToggle ? 'core' : 'tuning');
    const section = CATEGORY_SECTION[category] || 'Performance tuning';
    const isJsonValue = schema?.inputType === 'json' || (typeof value === 'string' && /^\s*\{[\s\S]*\}\s*$/.test(value));
    const inputType = flagToggle ? 'boolean' : isJsonValue ? 'json' : schema?.inputType || (spec?.type === 'integer' || spec?.type === 'number' ? spec.type : undefined);
    return {
        ...leaf,
        key: `${leaf.key}:${flag}`,
        value: flagToggle ? !flag.startsWith('--no-') : value,
        sourceValue: leaf.value,
        encode,
        readOnly,
        role: resolvedRole,
        target,
        flag,
        isFlagToggle: flagToggle,
        positiveFlag: schema?.positiveFlag || (flag.startsWith('--no-') ? `--${flag.slice(5)}` : flag),
        negativeFlag: schema?.negativeFlag,
        removable: removable && !readOnly && !PROTECTED_REMOVAL_FLAGS.has(flag),
        title: roleTitle,
        section,
        order: schema?.order ?? 90,
        inputType,
        min: schema?.min ?? spec?.min,
        max: schema?.max ?? spec?.max,
        step: schema?.step,
        options: schema?.options ?? spec?.options,
        suggestions: schema?.suggestions,
        unit: schema?.unit,
        jsonFields: schema?.jsonFields,
        hint: readOnly
            ? 'Enabled by this source recipe. Edit this flag in the YAML view.'
            : schema?.hint || spec?.hint || `Value passed to ${flag}; keep the format accepted by the selected engine.`,
        sourceKey: flag,
    };
}
function activeEppConfigFiles(documents) {
    const files = new Set();
    for (const doc of documents) {
        if (doc?.kind !== 'Deployment') continue;
        const containers = doc?.spec?.template?.spec?.containers || [];
        for (const container of containers) {
            const args = [...(container?.command || []), ...(container?.args || [])];
            for (let i = 0; i < args.length; i += 1) {
                const token = String(args[i] || '');
                const inline = token.match(/^--?config-file=(?:.*\/)?([^\s/]+\.ya?ml)$/i);
                if (inline) { files.add(inline[1]); continue; }
                if (/^--?config-file$/i.test(token) && i + 1 < args.length) {
                    const next = String(args[i + 1] || '').match(/^(?:.*\/)?([^\s/]+\.ya?ml)$/i);
                    if (next) files.add(next[1]);
                }
            }
        }
    }
    return files;
}

function embeddedRouterFields(leaf, configKey, entity) {
    if (typeof leaf.value !== 'string' || !/kind:\s*EndpointPickerConfig\b/.test(leaf.value)) return [];
    let parsed;
    try { parsed = yaml.load(leaf.value, { schema: yaml.JSON_SCHEMA }); } catch { return []; }
    if (!parsed || typeof parsed !== 'object' || parsed.kind !== 'EndpointPickerConfig') return [];
    const match = routerScopes[entity?.id];
    if (entity?.kind === 'capability' && !match && !['coordinator'].includes(entity.id)) return [];
    const results = [];
    const visit = (value, innerPath) => {
        if (value && typeof value === 'object') {
            for (const [k, child] of Object.entries(value)) {
                if (['__proto__', 'constructor', 'prototype'].includes(k)) continue;
                visit(child, [...innerPath, Array.isArray(value) ? Number(k) : k]);
            }
            return;
        }
        if (!['string', 'number', 'boolean'].includes(typeof value)) return;
        const lastKey = innerPath.at(-1);
        if (['apiVersion', 'kind', 'name', 'type', 'pluginRef', 'port', 'modelName', 'pluginsConfigFile'].includes(lastKey)) return;
        const ancestors = innerPath.map((_, index) => at(parsed, innerPath.slice(0, index)));
        const owner = ancestors
            .filter(item => item && typeof item === 'object' && !Array.isArray(item))
            .map(item => item.type || item.pluginRef || item.name)
            .filter(Boolean)
            .join(' / ');
        const identity = `${owner} ${innerPath.join('.')}`;
        if (match && !match.test(identity) && !(entity.id === 'latency' && ['ttftSource', 'maxTTFTPenaltyMs', 'ttftWeight', 'tpotWeight'].includes(lastKey))) return;
        const innerType = typeof value;
        const schema = ROUTER_PARAMETER_SCHEMA[lastKey];
        const paramPath = innerPath.join('.');
        results.push({
            ...leaf,
            key: `${leaf.key}:${paramPath}`,
            value,
            type: 'string',
            inputType: innerType,
            order: schema?.order ?? 60,
            min: schema?.min,
            max: schema?.max,
            step: schema?.step,
            options: schema?.options,
            unit: schema?.unit,
            title: label(lastKey),
            section: owner ? `Router · ${owner}` : `Router · ${configKey}`,
            sourceKey: `${configKey} · ${owner ? `${owner}.` : ''}${lastKey}`,
            hint: routerHints[lastKey] || (lastKey === 'weight'
                ? 'Relative contribution of this plugin to endpoint scoring.'
                : `Router setting in ${configKey} for ${owner || 'Endpoint Picker'}.`),
            encode: raw => {
                const converted = innerType === 'boolean' ? raw === 'true' : innerType === 'number' ? Number(raw) : raw;
                if (innerType === 'number' && (!String(raw).trim() || !Number.isFinite(converted))) {
                    throw new Error('Enter a finite number.');
                }
                const next = structuredClone(parsed);
                let target = next;
                for (const segment of innerPath.slice(0, -1)) target = target[segment];
                target[innerPath.at(-1)] = converted;
                return yaml.dump(next, { lineWidth: -1, noRefs: true });
            },
        });
    };
    visit(parsed, []);
    return results;
}

/** Show only runtime fields owned by this node; keep original paths and types for writes. */
export function nodeSourceFields(documents, entity) {
    const moduleScope = { 'cpu-cache': 'cache', 'cache-plane': 'cache', 'index-service': 'index' }[entity?.id];
    if (moduleScope) entity = { ...entity, id: moduleScope, kind: 'capability' };
    const activeEppFiles = activeEppConfigFiles(documents);
    const targets = findModelServerTargets(documents, entity);
    const targetByPath = new Map(targets.map(item => [item.containerPath.join('.'), item]));
    const fields = [];
    for (const leaf of sourceParameterLeaves(documents)) {
        const parent = at(documents, leaf.path.slice(0, -1));
        const ancestors = leaf.path.map((_, index) => at(documents, leaf.path.slice(0, index)));
        const roles = ancestors.flatMap(value => [value?.metadata?.labels?.['llm-d.ai/role'], value?.template?.metadata?.labels?.['llm-d.ai/role']]).filter(Boolean);
        const role = roles.at(-1) || '';
        if (role && ['prefill', 'prefill-worker', 'decode', 'decode-worker'].includes(entity?.id) && !entity.id.startsWith(role)) continue;
        const containerIndex = leaf.path.findIndex(key => key === 'containers');
        const containerPathKey = containerIndex >= 0 ? leaf.path.slice(0, containerIndex + 2).join('.') : '';
        const target = targetByPath.get(containerPathKey) || null;
        const container = containerIndex >= 0 ? at(documents, leaf.path.slice(0, containerIndex + 2))?.name : null;
        const context = [role, container].filter(Boolean).join(' / ') || documents[leaf.path[0]]?.kind;
        if (['args', 'command'].includes(leaf.path.at(-2)) && typeof leaf.value === 'string') {
            const arg = leaf.value.match(/^(--[\w-]+)(?:=([\s\S]*))?$/);
            const editableArrayArg = leaf.path.at(-2) === 'args' && Boolean(target) && !target.isShellScript;
            if (arg && accepts(entity, arg[1])) {
                if (arg[2] !== undefined) {
                    fields.push(argumentField(leaf, arg[1], arg[2], raw => `${arg[1]}=${raw}`, context, { role, target, removable: editableArrayArg }));
                } else {
                    const next = parent[Number(leaf.path.at(-1)) + 1];
                    if (typeof next === 'string' && !next.startsWith('--')) {
                        const path = [...leaf.path.slice(0, -1), Number(leaf.path.at(-1)) + 1];
                        fields.push(argumentField({ ...leaf, path, key: path.join('.'), value: next }, arg[1], next, raw => raw, context, { role, target, removable: editableArrayArg }));
                    } else if (editableArrayArg && !(entity?.id === 'prefix' && /^--(?:no-)?enable-prefix-caching$/.test(arg[1])) && !(entity?.id === 'chunked' && /^--(?:no-)?enable-chunked-prefill$/.test(arg[1]))) {
                        fields.push(argumentField(leaf, arg[1], !arg[1].startsWith('--no-'), raw => raw, context, { role, target, flagToggle: true, removable: true }));
                    } else {
                        fields.push(argumentField(leaf, arg[1], arg[1].startsWith('--no-') ? 'Disabled' : 'Enabled', raw => raw, context, { role, readOnly: true }));
                    }
                }
            } else if (!arg && /\s/.test(leaf.value)) {
                // Expose literal scalar arguments only. Never evaluate shell expressions.
                for (const match of leaf.value.matchAll(/(--[\w-]+)(?:=|\s+)(?:"([^"\n]*)"|'([^'\n]*)'|([^\s\\;|]+))/g)) {
                    const value = match[2] ?? match[3] ?? match[4];
                    if (!accepts(entity, match[1]) || value.startsWith('--') || /[$`]/.test(value)) continue;
                    const offset = match.index + match[0].indexOf(value, match[1].length);
                    const quote = match[2] !== undefined ? '"' : match[3] !== undefined ? "'" : '';
                    fields.push(argumentField(leaf, match[1], value, raw => {
                        if (raw.includes(quote || ' ') || /[\n`$;|]/.test(raw)) throw new Error('Use a literal value; shell syntax belongs in the advanced source editor.');
                        return leaf.value.slice(0, offset) + raw + leaf.value.slice(offset + value.length);
                    }, context, { role }));
                }
            }
            continue;
        }
        const key = leaf.path.at(-1), pathText = leaf.path.join('.');
        if (key === 'value' && parent?.name && leaf.path.includes('env') && accepts(entity, parent.name)) {
            const envSchema = ENV_PARAMETER_SCHEMA[parent.name];
            fields.push({
                ...leaf,
                role,
                target,
                envName: parent.name,
                removable: Boolean(target),
                title: [role && label(role), envSchema?.label || label(parent.name)].filter(Boolean).join(' '),
                section: CATEGORY_SECTION.advanced,
                order: envSchema?.order ?? 100,
                inputType: envSchema?.inputType,
                min: envSchema?.min,
                max: envSchema?.max,
                options: envSchema?.options,
                suggestions: envSchema?.suggestions,
                unit: envSchema?.unit,
                hint: envSchema?.hint || 'Environment value used by this container. Keep the source format.',
                sourceKey: parent.name,
            });
        } else if (/\.(?:requests|limits)\./.test(pathText) && (!entity || entity.kind === 'module' || ['parallel', 'transfer', 'wide-ep'].includes(entity.id))) {
            const isLimit = leaf.path.at(-2) === 'limits';
            fields.push({
                ...leaf,
                role,
                title: [role && label(role), `${label(leaf.path.at(-2))}: ${key}`].filter(Boolean).join(' '),
                section: CATEGORY_SECTION.resources,
                order: (isLimit ? 50 : 30) + (/cpu/i.test(key) ? 1 : /memory/i.test(key) ? 2 : 5),
                hint: 'Kubernetes resource quantity; requests reserve capacity and limits cap usage.',
                sourceKey: pathText,
            });
        } else if (['replicas', 'minReplicas', 'maxReplicas', 'minReplicaCount', 'maxReplicaCount', 'pollingInterval', 'cooldownPeriod', 'threshold', 'activationThreshold', 'concurrency'].includes(key) && (!entity || entity.kind === 'module' || !engineScopes[entity.id] || entity.id === 'transfer') && !routerScopes[entity?.id]) {
            const isCoreScaling = ['scaling', 'keda', 'actuation'].includes(entity?.id);
            fields.push({
                ...leaf,
                role,
                title: [role && label(role), label(key)].filter(Boolean).join(' '),
                section: isCoreScaling ? CATEGORY_SECTION.core : CATEGORY_SECTION.resources,
                order: key === 'replicas' ? 5 : /minReplica/i.test(key) ? 10 : /maxReplica/i.test(key) ? 12 : 20,
                inputType: typeof leaf.value === 'number' ? 'integer' : undefined,
                min: /replica/i.test(key) ? 0 : 1,
                hint: /replica/i.test(key) ? 'Number of workload instances for this resource.' : /Interval|Period/.test(key) ? 'Controller interval in seconds, as declared by the source.' : 'Controller target from the selected recipe.',
                sourceKey: pathText,
            });
        } else if (leaf.path[1] === 'data' && documents[leaf.path[0]]?.kind === 'ConfigMap' && typeof leaf.value === 'string' && /kind:\s*EndpointPickerConfig\b/.test(leaf.value)) {
            if (!activeEppFiles.size || activeEppFiles.has(key)) {
                fields.push(...embeddedRouterFields(leaf, key, entity));
            }
        } else if (leaf.path[1] === 'data' && accepts(entity, key) && engineScopes[entity?.id]?.test(key)) {
            fields.push({
                ...leaf,
                role,
                title: label(key),
                section: CATEGORY_SECTION.tuning,
                order: 80,
                hint: 'Configuration consumed by the selected connector. Preserve its YAML or JSON format.',
                sourceKey: key,
            });
        }
    }
    return sortFields(fields);
}

/** Suggest curated engine flags and env vars that can be added for this optimization point. */
export function nodeSuggestedParameters(documents, entity) {
    const scopeId = ({ 'cpu-cache': 'cache', 'cache-plane': 'cache', 'index-service': 'index', 'prefill-worker': 'prefill', 'decode-worker': 'decode' })[entity?.id] || entity?.id;
    const profile = CAPABILITY_PROFILES[scopeId];
    if (!profile || routerScopes[scopeId]) return { targets: [], flags: [], envs: [] };
    const targets = findModelServerTargets(documents, entity).filter(target => !target.isShellScript);
    if (!targets.length) return { targets: [], flags: [], envs: [] };
    const flags = (profile.suggestedFlags || [])
        .map(flag => ({ flag, ...(ENGINE_PARAMETER_SCHEMA[flag] || { label: label(flag), defaultValue: '' }) }));
    const envs = (profile.suggestedEnvs || [])
        .map(name => ({ name, ...(ENV_PARAMETER_SCHEMA[name] || { label: label(name), defaultValue: '' }) }));
    return {
        targets,
        flags,
        envs,
        acceptsKey: key => accepts({ ...entity, id: scopeId }, key),
    };
}

/** Filter actual EPP plugin fields by owner; identity/reference fields are never tuning knobs. */
export function nodeRouterFields(document, entity) {
    const fields = document.leaves.flatMap(leaf => {
        if (entity?.kind === 'module' && ['request', 'service'].includes(entity.id)) {
            if (leaf.embedded || !/^router\.(?:extraServicePorts|gateway|service|httpRoute)\./.test(leaf.key)) return [];
            if (['name', 'kind', 'apiVersion'].includes(leaf.path.at(-1))) return [];
            return [{ ...leaf, title: label(leaf.path.at(-1)), section: 'Service & ingress', order: 20, sourceKey: leaf.key, hint: 'Endpoint setting from the selected routing configuration.' }];
        }
        const lastKey = leaf.path.at(-1);
        if (['apiVersion', 'kind', 'name', 'type', 'pluginRef', 'port', 'modelName', 'pluginsConfigFile'].includes(lastKey)) return [];
        const root = leaf.embedded ? yaml.load(at(document.values, leaf.embedded), { schema: yaml.JSON_SCHEMA }) : document.values;
        const ancestors = leaf.path.map((_, index) => at(root, leaf.path.slice(0, index)));
        const owner = ancestors.filter(value => value && typeof value === 'object' && !Array.isArray(value)).map(value => value.type || value.pluginRef || value.name).filter(Boolean).join(' / ');
        const identity = `${owner} ${leaf.path.join('.')}`;
        const match = routerScopes[entity?.id];
        if (match && !match.test(identity) && !(entity.id === 'latency' && ['ttftSource', 'maxTTFTPenaltyMs', 'ttftWeight', 'tpotWeight'].includes(lastKey))) return [];
        if (entity?.kind === 'capability' && !match && !['coordinator'].includes(entity.id)) return [];
        if (!leaf.embedded && !/(?:epp\.(?:flags|resources|replicas)|tracing|sampling|inferencePool\.failureMode|modelServers\.protocol)/.test(leaf.key)) return [];
        const epp = !leaf.embedded && /(?:^|\.)epp\./.test(leaf.key);
        const schema = ROUTER_PARAMETER_SCHEMA[lastKey];
        return [{
            ...leaf,
            title: epp ? `EPP ${label(lastKey).toLowerCase()}` : label(lastKey),
            section: epp ? 'Endpoint Picker (EPP) deployment' : owner ? `Plugin: ${owner}` : 'Routing & plugins',
            order: schema?.order ?? (epp ? 70 : 50),
            inputType: schema?.inputType || (typeof leaf.value === 'boolean' ? 'boolean' : typeof leaf.value === 'number' ? 'number' : undefined),
            min: schema?.min,
            max: schema?.max,
            step: schema?.step,
            options: schema?.options,
            unit: schema?.unit,
            sourceKey: leaf.key,
            hint: routerHints[lastKey] || (lastKey === 'weight' ? 'Relative contribution of this plugin to endpoint scoring.' : `Source setting for ${owner || 'the router'}. Unspecified built-in defaults are inherited.`),
        }];
    });
    if (entity?.id === 'load-routing') {
        const existingKeys = new Set(fields.map(item => item.key));
        const customConfigs = document.values?.router?.epp?.pluginsCustomConfig || {};
        const activeFile = document.values?.router?.epp?.pluginsConfigFile;
        const entries = activeFile && typeof customConfigs[activeFile] === 'string'
            ? [[activeFile, customConfigs[activeFile]]]
            : Object.entries(customConfigs).filter(([, text]) => typeof text === 'string');
        for (const [configFile, text] of entries) {
            let parsed;
            try { parsed = yaml.load(text, { schema: yaml.JSON_SCHEMA }); } catch { continue; }
            if (!parsed || typeof parsed !== 'object') continue;
            const embedded = ['router', 'epp', 'pluginsCustomConfig', configFile];
            const plugins = Array.isArray(parsed.plugins) ? parsed.plugins : [];
            const scorerIndex = plugins.findIndex(item => item?.type === 'token-load-scorer');
            if (scorerIndex >= 0) {
                const scorerName = plugins[scorerIndex].name || plugins[scorerIndex].type;
                const qPath = ['plugins', String(scorerIndex), 'parameters', 'queueThresholdTokens'];
                const qKey = [...embedded, ...qPath].join('.');
                if (!existingKeys.has(qKey)) {
                    const qSchema = ROUTER_PARAMETER_SCHEMA.queueThresholdTokens;
                    fields.push({
                        path: qPath, embedded, value: 4194304, type: 'number', virtual: true,
                        id: JSON.stringify([embedded, qPath]),
                        key: qKey,
                        title: label('queueThresholdTokens'),
                        section: `Plugin: ${scorerName}`,
                        order: qSchema.order, inputType: qSchema.inputType, min: qSchema.min, step: qSchema.step, unit: qSchema.unit,
                        sourceKey: `${configFile} · ${scorerName}.queueThresholdTokens`,
                        hint: routerHints.queueThresholdTokens,
                    });
                }
                const profiles = Array.isArray(parsed.schedulingProfiles) ? parsed.schedulingProfiles : [];
                profiles.forEach((profile, pIdx) => {
                    const pPlugins = Array.isArray(profile?.plugins) ? profile.plugins : [];
                    const refIdx = pPlugins.findIndex(item => item?.pluginRef === scorerName || item?.pluginRef === 'token-load-scorer');
                    if (refIdx < 0) return;
                    const wPath = ['schedulingProfiles', String(pIdx), 'plugins', String(refIdx), 'weight'];
                    const wKey = [...embedded, ...wPath].join('.');
                    if (existingKeys.has(wKey)) return;
                    const wSchema = ROUTER_PARAMETER_SCHEMA.weight;
                    fields.push({
                        path: wPath, embedded, value: 1, type: 'number', virtual: true,
                        id: JSON.stringify([embedded, wPath]),
                        key: wKey,
                        title: profiles.length > 1 ? `${label(profile.name || `profile ${pIdx + 1}`)} weight` : 'Weight',
                        section: `Plugin: ${scorerName}`,
                        order: wSchema.order, inputType: wSchema.inputType, min: wSchema.min, step: wSchema.step,
                        sourceKey: `${configFile} · ${profile.name || 'default'}.${scorerName}.weight`,
                        hint: 'Relative contribution of token-load-scorer to endpoint scoring (default 1).',
                    });
                });
            }
            const producerIndex = plugins.findIndex(item => item?.type === 'inflight-load-producer');
            if (producerIndex >= 0) {
                const producerName = plugins[producerIndex].name || plugins[producerIndex].type;
                const oPath = ['plugins', String(producerIndex), 'parameters', 'addEstimatedOutputTokens'];
                const oKey = [...embedded, ...oPath].join('.');
                if (!existingKeys.has(oKey)) {
                    const oSchema = ROUTER_PARAMETER_SCHEMA.addEstimatedOutputTokens;
                    fields.push({
                        path: oPath, embedded, value: false, type: 'boolean', virtual: true,
                        id: JSON.stringify([embedded, oPath]),
                        key: oKey,
                        title: label('addEstimatedOutputTokens'),
                        section: `Plugin: ${producerName}`,
                        order: oSchema.order, inputType: oSchema.inputType,
                        sourceKey: `${configFile} · ${producerName}.addEstimatedOutputTokens`,
                        hint: routerHints.addEstimatedOutputTokens,
                    });
                }
            }
        }
    }
    return sortFields(fields);
}
