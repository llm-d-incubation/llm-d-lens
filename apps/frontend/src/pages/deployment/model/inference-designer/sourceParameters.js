/** Enumerate the actual rendered resource fields; no stale engine flag schema. */
export function sourceParameterLeaves(documents) {
    const leaves = [];
    const visit = (value, path) => {
        if (value && typeof value === 'object') {
            for (const [key, child] of Object.entries(value)) {
                if (['__proto__', 'constructor', 'prototype'].includes(key)) throw new Error('Unsafe parameter key.');
                visit(child, [...path, Array.isArray(value) ? Number(key) : key]);
            }
        } else if (['string', 'number', 'boolean'].includes(typeof value)) leaves.push({ path, key: path.join('.'), value, type: typeof value });
    };
    visit(documents, []);
    return leaves;
}

const IDENTITY_BRANCHES = new Set(['metadata', 'selector', 'labels', 'annotations', 'matchLabels', 'status']);
const IDENTITY_LEAVES = new Set(['apiVersion', 'kind', 'name']);
const CONTAINER_FIELDS = new Set(['image', 'resources', 'args', 'command', 'env']);

/** Replicas, images, resources, engine flags and env values; everything else stays in the YAML view. */
export function reviewParameterLeaves(documents) {
    const at = path => path.reduce((value, key) => value?.[key], documents);
    return sourceParameterLeaves(documents).flatMap(leaf => {
        const { path } = leaf;
        if (path.slice(1, -1).some(key => IDENTITY_BRANCHES.has(key)) || IDENTITY_LEAVES.has(path.at(-1))) return [];
        const container = path.lastIndexOf('containers');
        const field = container >= 0 ? path[container + 2] : undefined;
        if (path.at(-1) !== 'replicas' && !CONTAINER_FIELDS.has(field)) return [];
        const containerName = container >= 0 ? at(path.slice(0, container + 2))?.name : '';
        const prefix = containerName ? `${containerName} · ` : '';
        const parent = path.at(-2), index = path.at(-1);
        if (['args', 'command'].includes(parent)) {
            const token = String(leaf.value), previous = at(path.slice(0, -1))[index - 1];
            const flag = token.match(/^(--[\w-]+)=/)?.[1];
            if (flag) return [{ ...leaf, title: prefix + flag, value: token.slice(flag.length + 1), encode: raw => `${flag}=${raw}` }];
            if (token.startsWith('-')) return [];
            return [{ ...leaf, title: prefix + (typeof previous === 'string' && /^--[\w-]+$/.test(previous) ? previous : `${parent} ${index + 1}`) }];
        }
        if (field === 'env') return path.at(-3) === 'env' && index === 'value' ? [{ ...leaf, title: `${prefix}env ${at(path.slice(0, -1)).name}` }] : [];
        if (field === 'resources') return [{ ...leaf, title: `${prefix}${parent} ${index}` }];
        return [{ ...leaf, title: prefix + index }];
    });
}
export function sourceParameterEdit(leaf, raw) {
    const value = leaf.type === 'number' ? Number(raw) : leaf.type === 'boolean' ? raw === 'true' : raw;
    if (leaf.type === 'number' && (!raw.trim() || !Number.isFinite(value))) throw new Error('Enter a finite number.');
    return { path: leaf.path, value };
}

const same = (left, right) => JSON.stringify(left) === JSON.stringify(right);
const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);

function namedItems(values, path) {
    if (values.every(item => object(item) && (item.metadata?.name || item.name))) {
        const entries = values.map(item => [item.metadata?.name
            ? [item.apiVersion, item.kind, item.metadata.namespace, item.metadata.name].join('/')
            : item.name, item]);
        return new Set(entries.map(([key]) => key)).size === entries.length ? entries : null;
    }
    if (['args', 'command'].includes(path.at(-1)) && values.every(item => typeof item === 'string')) {
        const entries = [];
        for (let index = 0; index < values.length; index += 1) {
            const token = values[index];
            const key = token.match(/^(--[\w-]+)(?:=|$)/)?.[1];
            const tokens = [token];
            if (key && !token.includes('=') && index + 1 < values.length && !values[index + 1].startsWith('--')) tokens.push(values[++index]);
            entries.push([key || `position:${index}`, tokens]);
        }
        return new Set(entries.map(([key]) => key)).size === entries.length ? entries : null;
    }
    return null;
}

function mergeParameters(base, edited, next, path = []) {
    if (same(base, edited)) return next;
    if (same(base, next) || same(edited, next)) return edited;
    if ([base, edited, next].every(object)) {
        const result = {};
        for (const key of new Set([...Object.keys(next), ...Object.keys(edited), ...Object.keys(base)])) {
            const value = mergeParameters(base[key], edited[key], next[key], [...path, key]);
            if (value !== undefined) result[key] = value;
        }
        return result;
    }
    if ([base, edited, next].every(Array.isArray)) {
        const groups = [base, edited, next].map(items => namedItems(items, path));
        if (groups.every(Boolean)) {
            const [before, changes, generated] = groups.map(items => new Map(items));
            const result = [];
            for (const key of new Set([...generated.keys(), ...changes.keys(), ...before.keys()])) {
                // Argument groups are atomic: a changed connector must not be partially merged.
                const value = ['args', 'command'].includes(path.at(-1))
                    ? same(before.get(key), changes.get(key)) ? generated.get(key)
                        : same(before.get(key), generated.get(key)) || same(changes.get(key), generated.get(key)) ? changes.get(key)
                            : null
                    : mergeParameters(before.get(key), changes.get(key), generated.get(key), [...path, key]);
                if (value === null) throw new Error(`Parameter edit conflicts with the changed optimization at ${[...path, key].join('.')}. Your edits are preserved; undo the conflicting change before applying.`);
                if (value !== undefined) result.push(value);
            }
            return ['args', 'command'].includes(path.at(-1)) ? result.flat() : result;
        }
        if (base.length === edited.length && base.length === next.length) {
            return base.map((value, index) => mergeParameters(value, edited[index], next[index], [...path, index]));
        }
    }
    throw new Error(`Parameter edit conflicts with the changed optimization at ${path.join('.') || 'deployment'}. Your edits are preserved; undo the conflicting change before applying.`);
}

/** Rebase explicit edits only; incompatible changes fail instead of discarding user values. */
export function rebaseFinalConfiguration(saved, result) {
    const baseContent = result.files.find(file => file.name === 'deployment.yaml')?.content;
    if (!baseContent) throw new Error('The rendered deployment is missing deployment.yaml.');
    if (!saved) return { baseChecksum: result.compositionChecksum, baseContent, content: baseContent };
    if (saved.baseChecksum === result.compositionChecksum) return { ...saved, baseContent: saved.baseContent || baseContent };
    if (!saved.baseContent) throw new Error('This saved configuration has no edit baseline. Restore its original optimization selection or explicitly discard final parameter edits before changing it.');
    const documents = [saved.baseContent, saved.content, baseContent].map(content => yaml.loadAll(content).filter(Boolean));
    for (const value of documents) sourceParameterLeaves(value);
    const merged = mergeParameters(...documents);
    return { baseChecksum: result.compositionChecksum, baseContent, content: merged.map(doc => yaml.dump(doc, { noRefs: true, lineWidth: -1 })).join('---\n') };
}

const PROTECTED_FLAGS = /^--(model|served-model-name|tokenizer|host|port|api-key)$/i;
const PROTECTED_ENVS = /^(hf[_-]token|huggingface[_-]hub[_-]token|.*password.*|.*secret.*|.*credential.*)$/i;
const SIDECAR_CONTAINERS = /(?:^|[-_])(epp|router|proxy|sidecar|init|download|metrics|exporter)(?:$|[-_])/i;

function containerAt(documents, path) {
    return path.reduce((value, key) => value?.[key], documents);
}

/** Locate editable model-server containers scoped to the selected entity. */
export function findModelServerTargets(documents, entity) {
    const targets = [];
    const visit = (node, path, role) => {
        if (!node || typeof node !== 'object') return;
        const nextRole = node?.metadata?.labels?.['llm-d.ai/role'] || node?.template?.metadata?.labels?.['llm-d.ai/role'] || role;
        if (Array.isArray(node.containers)) {
            node.containers.forEach((container, index) => {
                if (!container || typeof container !== 'object') return;
                const name = container.name || `container-${index}`;
                if (SIDECAR_CONTAINERS.test(name)) return;
                if (nextRole && ['prefill', 'prefill-worker', 'decode', 'decode-worker'].includes(entity?.id) && !entity.id.startsWith(nextRole)) return;
                const isShellScript = Boolean(container.command?.some(arg => /(?:^|\/)b?a?sh$/.test(String(arg))) && Array.isArray(container.args) && container.args.length === 1 && /\s/.test(String(container.args[0])));
                const containerPath = [...path, 'containers', index];
                const roleLabel = nextRole ? nextRole.replace(/^./, c => c.toUpperCase()) : '';
                targets.push({
                    id: containerPath.join('.'),
                    docIndex: path[0],
                    containerPath,
                    role: nextRole || '',
                    containerName: name,
                    label: [roleLabel, name].filter(Boolean).join(' / '),
                    isShellScript,
                });
            });
            return;
        }
        if (Array.isArray(node)) node.forEach((item, index) => visit(item, [...path, index], nextRole));
        else for (const [key, child] of Object.entries(node)) {
            if (['metadata', 'status'].includes(key)) continue;
            visit(child, [...path, key], nextRole);
        }
    };
    documents.forEach((doc, index) => {
        if (doc && typeof doc === 'object') visit(doc, [index], doc?.metadata?.labels?.['llm-d.ai/role'] || '');
    });
    return targets;
}

function stripFlagFromArgs(args, flags, { booleanOnly = false } = {}) {
    const patterns = flags.filter(Boolean).map(flag => new RegExp(`^${flag.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(?:=|$)`));
    const next = [];
    for (let i = 0; i < args.length; i += 1) {
        const token = String(args[i]);
        if (patterns.some(pattern => pattern.test(token))) {
            if (!token.includes('=') && i + 1 < args.length) {
                const nextToken = String(args[i + 1]);
                if (booleanOnly ? /^(?:true|false)$/i.test(nextToken) : !nextToken.startsWith('--')) i += 1;
            }
            continue;
        }
        next.push(args[i]);
    }
    return next;
}

/** Toggle a boolean CLI flag (e.g. --enable-prefix-caching / --enforce-eager) in container args. */
export function toggleContainerFlag(documents, target, positiveFlag, negativeFlag, enabled) {
    if (!positiveFlag || PROTECTED_FLAGS.test(positiveFlag)) throw new Error(`Flag ${positiveFlag || ''} cannot be toggled here.`);
    const next = structuredClone(documents);
    const container = containerAt(next, target.containerPath);
    if (!container) throw new Error('Target container no longer exists.');
    if (target.isShellScript) throw new Error('This container uses an inline shell script; toggle flags in the YAML view.');
    container.args = stripFlagFromArgs(Array.isArray(container.args) ? container.args : [], [positiveFlag, negativeFlag], { booleanOnly: true });
    if (enabled) container.args.push(positiveFlag);
    else if (negativeFlag) container.args.push(negativeFlag);
    return next;
}

/** Add or update a CLI argument on a target model-server container. */
export function upsertContainerArg(documents, target, flag, value) {
    const cleanFlag = String(flag || '').trim();
    if (!/^--[a-zA-Z0-9][\w-]*$/.test(cleanFlag)) throw new Error('Flag must start with -- and contain only letters, digits, hyphens, or underscores.');
    if (PROTECTED_FLAGS.test(cleanFlag)) throw new Error(`${cleanFlag} is managed by deployment setup and cannot be modified here.`);
    const next = structuredClone(documents);
    const container = containerAt(next, target.containerPath);
    if (!container) throw new Error('Target container no longer exists.');
    if (target.isShellScript) throw new Error('This container uses an inline shell script; edit parameters in the YAML view.');
    const args = Array.isArray(container.args) ? [...container.args] : [];
    const bare = value === null || value === undefined || value === '';
    const formatted = bare ? cleanFlag : `${cleanFlag}=${value}`;
    const existingIndex = args.findIndex(token => {
        const str = String(token);
        return str === cleanFlag || str.startsWith(`${cleanFlag}=`);
    });
    if (existingIndex >= 0) {
        const existing = String(args[existingIndex]);
        if (existing.includes('=')) {
            args[existingIndex] = formatted;
        } else if (!bare && existingIndex + 1 < args.length && !String(args[existingIndex + 1]).startsWith('--')) {
            args[existingIndex + 1] = String(value);
        } else if (bare) {
            args[existingIndex] = cleanFlag;
        } else {
            args[existingIndex] = formatted;
        }
    } else {
        args.push(formatted);
    }
    container.args = args;
    return next;
}

/** Remove a CLI argument from a target model-server container. */
export function removeContainerArg(documents, target, flag) {
    const cleanFlag = String(flag || '').trim();
    if (PROTECTED_FLAGS.test(cleanFlag)) throw new Error(`${cleanFlag} is required and cannot be removed.`);
    const next = structuredClone(documents);
    const container = containerAt(next, target.containerPath);
    if (!container) throw new Error('Target container no longer exists.');
    if (target.isShellScript) throw new Error('This container uses an inline shell script; edit parameters in the YAML view.');
    container.args = stripFlagFromArgs(Array.isArray(container.args) ? container.args : [], [cleanFlag]);
    return next;
}

/** Add or update an environment variable on a target model-server container. */
export function upsertContainerEnv(documents, target, name, value) {
    const cleanName = String(name || '').trim();
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(cleanName)) throw new Error('Environment variable name must use letters, digits, and underscores.');
    if (PROTECTED_ENVS.test(cleanName)) throw new Error(`${cleanName} is a protected secret and cannot be edited here.`);
    const next = structuredClone(documents);
    const container = containerAt(next, target.containerPath);
    if (!container) throw new Error('Target container no longer exists.');
    container.env = Array.isArray(container.env) ? [...container.env] : [];
    const index = container.env.findIndex(item => item?.name === cleanName);
    if (index >= 0) container.env[index] = { ...container.env[index], value: String(value ?? '') };
    else container.env.push({ name: cleanName, value: String(value ?? '') });
    return next;
}

/** Remove an environment variable from a target model-server container. */
export function removeContainerEnv(documents, target, name) {
    const cleanName = String(name || '').trim();
    if (PROTECTED_ENVS.test(cleanName)) throw new Error(`${cleanName} is protected and cannot be removed.`);
    const next = structuredClone(documents);
    const container = containerAt(next, target.containerPath);
    if (!container) throw new Error('Target container no longer exists.');
    container.env = (Array.isArray(container.env) ? container.env : []).filter(item => item?.name !== cleanName);
    return next;
}
import yaml from 'js-yaml';
