import { useEffect, useMemo, useRef, useState } from 'react';
import { ArrowLeft, Plus, Trash2 } from 'lucide-react';
import { cn } from '../../../../shared/lib/cn';
import { FormError } from '../../../../shared/ui/FormError';
import { useSubmission } from '../../../../shared/lib/useSubmission';
import { Badge, Button, Input, Label, LoadingState, Modal, Textarea } from '../../../../shared/ui/index';
import { getDeploymentRuntimeConfig, updateDeploymentRuntimeConfig } from '../../../optimization';
import { deploymentTitle } from './deploymentPresentation';

const NAME_LIMIT = 120;
const DESCRIPTION_LIMIT = 1000;
const ENV_NAME_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;

const TABS = [
    ['basic', 'Basic'],
    ['params', 'Parameters & Env'],
    ['scaling', 'Scaling & Topology'],
];

function cloneWorkloads(list) {
    return (list || []).map((item) => ({
        role: item.role,
        name: item.name,
        kind: item.kind,
        slices: item.slices || 1,
        replicas: item.replicas ?? 1,
        tensor_parallel_size: item.tensor_parallel_size ?? 1,
        args: [...(item.args || [])],
        env: (item.env || []).map((entry) => ({ name: entry.name || '', value: entry.value ?? '' })),
        protected_env_names: [...(item.protected_env_names || [])],
        accelerator_resource: item.accelerator_resource || null,
    }));
}

function buildRuntimePayload(initialWorkloads, currentWorkloads) {
    const patches = [];
    for (const current of currentWorkloads) {
        const baseline = initialWorkloads.find((item) => item.role === current.role);
        if (!baseline) continue;
        const patch = { role: current.role };
        let changed = false;
        const replicas = Number(current.replicas);
        if (replicas !== baseline.replicas) {
            patch.replicas = replicas;
            changed = true;
        }
        const tp = Number(current.tensor_parallel_size);
        if (tp !== baseline.tensor_parallel_size) {
            patch.tensor_parallel_size = tp;
            changed = true;
        }
        const cleanArgs = current.args.map((arg) => arg.trim()).filter(Boolean);
        if (JSON.stringify(cleanArgs) !== JSON.stringify(baseline.args)) {
            patch.args = cleanArgs;
            changed = true;
        }
        const cleanEnv = current.env
            .filter((entry) => entry.name.trim() !== '' || entry.value !== '')
            .map((entry) => ({ name: entry.name.trim(), value: entry.value }));
        if (JSON.stringify(cleanEnv) !== JSON.stringify(baseline.env)) {
            patch.env = cleanEnv;
            changed = true;
        }
        if (changed) patches.push(patch);
    }
    return patches;
}

function validateWorkloads(workloads) {
    for (const item of workloads) {
        const replicas = Number(item.replicas);
        if (!Number.isInteger(replicas) || replicas < 1 || replicas > 100) {
            return `${item.role}: Replicas must be an integer between 1 and 100.`;
        }
        const tp = Number(item.tensor_parallel_size);
        if (!Number.isInteger(tp) || tp < 1 || tp > 64) {
            return `${item.role}: Tensor parallelism (TP) must be an integer between 1 and 64.`;
        }
        const seen = new Set();
        for (const entry of item.env) {
            const name = entry.name.trim();
            if (!name && !entry.value) continue;
            if (!ENV_NAME_RE.test(name)) {
                return `${item.role}: Environment variable name "${name || '(empty)'}" must match [A-Za-z_][A-Za-z0-9_]*.`;
            }
            if (seen.has(name)) {
                return `${item.role}: Duplicate environment variable "${name}".`;
            }
            if (item.protected_env_names.includes(name)) {
                return `${item.role}: "${name}" is managed by a secret or fieldRef and cannot be overwritten.`;
            }
            seen.add(name);
        }
    }
    return '';
}

function DiffPreview({ diff }) {
    if (!diff) {
        return <p className="text-xs text-theme-muted">No runtime configuration differences detected.</p>;
    }
    return (
        <pre className="max-h-80 overflow-auto rounded-lg border border-theme-border bg-theme-bg p-3 font-mono text-xs leading-relaxed">
            {diff.split('\n').map((line, index) => {
                const added = line.startsWith('+') && !line.startsWith('+++');
                const removed = line.startsWith('-') && !line.startsWith('---');
                const hunk = line.startsWith('@@');
                return (
                    <div
                        key={index}
                        className={cn(
                            'whitespace-pre-wrap break-all px-1',
                            added && 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300',
                            removed && 'bg-rose-500/15 text-rose-700 dark:text-rose-300',
                            hunk && 'text-sky-700 dark:text-sky-300',
                        )}
                    >
                        {line || ' '}
                    </div>
                );
            })}
        </pre>
    );
}

export function EditDeploymentModal({ deployment, onCancel, onSave, onRuntimeUpdate }) {
    const [tab, setTab] = useState('basic');
    const [displayName, setDisplayName] = useState(deployment?.display_name || '');
    const [description, setDescription] = useState(deployment?.description || '');
    const [runtimeLoading, setRuntimeLoading] = useState(false);
    const [runtimeError, setRuntimeError] = useState('');
    const [initialWorkloads, setInitialWorkloads] = useState([]);
    const [workloads, setWorkloads] = useState([]);
    const [activeRole, setActiveRole] = useState('decode');
    const [preview, setPreview] = useState(null);
    const [previewing, setPreviewing] = useState(false);
    const [previewError, setPreviewError] = useState('');
    const { pending: saving, error, run } = useSubmission('Failed to update deployment', { keepPendingOnSuccess: true });
    const nameRef = useRef(null);

    const canEditRuntime = Boolean(
        deployment?.execution_id && !deployment?.pending && ['ready', 'failed'].includes(deployment?.status),
    );

    useEffect(() => {
        nameRef.current?.focus();
    }, []);

    useEffect(() => {
        if (!canEditRuntime) return undefined;
        const controller = new AbortController();
        setRuntimeLoading(true);
        setRuntimeError('');
        getDeploymentRuntimeConfig(deployment.execution_id, controller.signal)
            .then((data) => {
                if (controller.signal.aborted) return;
                const list = cloneWorkloads(data?.workloads || []);
                setInitialWorkloads(list);
                setWorkloads(cloneWorkloads(list));
                if (list.length > 0) setActiveRole(list[0].role);
            })
            .catch((failure) => {
                if (!controller.signal.aborted) {
                    setRuntimeError(failure?.message || 'Unable to load live runtime configuration.');
                }
            })
            .finally(() => {
                if (!controller.signal.aborted) setRuntimeLoading(false);
            });
        return () => controller.abort();
    }, [canEditRuntime, deployment?.execution_id]);

    const runtimePatches = useMemo(
        () => buildRuntimePayload(initialWorkloads, workloads),
        [initialWorkloads, workloads],
    );

    if (!deployment) return null;

    const nameTooLong = displayName.trim().length > NAME_LIMIT;
    const descriptionTooLong = description.trim().length > DESCRIPTION_LIMIT;
    const metadataChanged =
        displayName.trim() !== (deployment.display_name || '')
        || description.trim() !== (deployment.description || '');
    const runtimeChanged = runtimePatches.length > 0;
    const runtimeValidationError = runtimeChanged ? validateWorkloads(workloads) : '';
    const invalid = nameTooLong || descriptionTooLong || Boolean(runtimeValidationError) || (!metadataChanged && !runtimeChanged);
    const busy = saving || previewing;

    const updateRole = (role, updater) => {
        setPreview(null);
        setPreviewError('');
        setWorkloads((current) => current.map((item) => (item.role === role ? updater(item) : item)));
    };

    const currentRoleWorkload = workloads.find((item) => item.role === activeRole) || workloads[0] || null;
    const totalAccelerators = workloads.reduce(
        (sum, item) => sum + (Number(item.slices) || 1) * (Number(item.replicas) || 0) * (Number(item.tensor_parallel_size) || 1),
        0,
    );

    const requestDiffPreview = async () => {
        if (invalid || busy) return;
        setPreviewing(true);
        setPreviewError('');
        try {
            const result = await updateDeploymentRuntimeConfig(deployment.execution_id, {
                workloads: runtimePatches,
                dryRun: true,
            });
            setPreview(result);
        } catch (failure) {
            setPreviewError(failure?.message || 'Failed to compute configuration diff.');
        } finally {
            setPreviewing(false);
        }
    };

    const confirmSave = async () => {
        if (invalid || busy) return;
        await run(async () => {
            let latestExecution = null;
            if (metadataChanged) {
                await onSave?.({
                    displayName: displayName.trim(),
                    description: description.trim(),
                    keepOpen: runtimeChanged,
                });
            }
            if (runtimeChanged) {
                const result = await updateDeploymentRuntimeConfig(deployment.execution_id, {
                    workloads: runtimePatches,
                    dryRun: false,
                });
                latestExecution = result?.execution || null;
                onRuntimeUpdate?.(latestExecution, { metadataChanged });
            }
        });
    };

    const submit = async (event) => {
        event.preventDefault();
        if (invalid || busy) return;
        if (runtimeChanged && !preview) {
            await requestDiffPreview();
            return;
        }
        await confirmSave();
    };

    return (
        <Modal
            isOpen
            size="lg"
            onClose={busy ? undefined : onCancel}
            title={preview ? 'Review changes & trigger rolling update' : 'Edit deployment'}
            subtitle={deploymentTitle(deployment)}
            closeOnBackdrop={!busy}
            closeOnEscape={!busy}
            footer={preview ? (
                <>
                    <Button variant="secondary" onClick={() => setPreview(null)} disabled={busy}>
                        <ArrowLeft size={14} /> Back to edit
                    </Button>
                    <Button variant="sky" type="button" isLoading={saving} disabled={busy} onClick={confirmSave}>
                        {saving ? 'Applying rolling update' : 'Confirm rolling update'}
                    </Button>
                </>
            ) : (
                <>
                    <Button variant="secondary" onClick={onCancel} disabled={busy}>Cancel</Button>
                    <Button variant="sky" type="submit" form="edit-deployment-form" isLoading={busy} disabled={invalid}>
                        {runtimeChanged ? (previewing ? 'Computing diff' : 'Review diff & update') : (saving ? 'Saving' : 'Save changes')}
                    </Button>
                </>
            )}
        >
            {preview ? (
                <div className="flex flex-col gap-4">
                    <p className="text-sm text-theme-muted">
                        Applying these changes patches the live Kubernetes workload and triggers a rolling update. Existing pods will be replaced gradually.
                    </p>
                    {metadataChanged && (
                        <div className="rounded-lg border border-theme-border bg-theme-bg px-3 py-2 text-xs text-theme-text">
                            Basic metadata (display name / description) will also be saved.
                        </div>
                    )}
                    <DiffPreview diff={preview.diff} />
                    <FormError message={error || previewError} />
                </div>
            ) : (
                <form id="edit-deployment-form" onSubmit={submit} className="flex flex-col gap-4">
                    <div role="tablist" aria-label="Edit deployment sections" className="flex flex-wrap gap-1 border-b border-theme-border pb-2">
                        {TABS.map(([id, label]) => (
                            <Button
                                key={id}
                                type="button"
                                role="tab"
                                size="sm"
                                variant={tab === id ? 'secondary' : 'ghost'}
                                aria-selected={tab === id}
                                disabled={id !== 'basic' && !canEditRuntime}
                                onClick={() => setTab(id)}
                            >
                                {label}
                            </Button>
                        ))}
                    </div>

                    {tab === 'basic' && (
                        <div className="flex flex-col gap-4">
                            <div>
                                <Label htmlFor="deployment-display-name">Display name</Label>
                                <Input
                                    id="deployment-display-name"
                                    ref={nameRef}
                                    value={displayName}
                                    onChange={(event) => setDisplayName(event.target.value)}
                                    placeholder={deployment.name || deployment.model || 'Deployment name'}
                                    maxLength={NAME_LIMIT}
                                    error={nameTooLong}
                                    disabled={busy}
                                />
                                <div className="mt-1 text-[10px] text-theme-muted">{displayName.trim().length}/{NAME_LIMIT}</div>
                            </div>

                            <div>
                                <Label htmlFor="deployment-description">Description</Label>
                                <Textarea
                                    id="deployment-description"
                                    value={description}
                                    onChange={(event) => setDescription(event.target.value)}
                                    placeholder="What is this deployment for?"
                                    maxLength={DESCRIPTION_LIMIT}
                                    rows={4}
                                    error={descriptionTooLong}
                                    disabled={busy}
                                />
                                <div className="mt-1 text-[10px] text-theme-muted">{description.trim().length}/{DESCRIPTION_LIMIT}</div>
                            </div>

                            {!canEditRuntime && (
                                <p className="rounded-lg border border-theme-border bg-theme-bg px-3 py-2 text-xs text-theme-muted">
                                    Runtime parameters and scaling can be edited once the deployment is ready or failed.
                                </p>
                            )}
                        </div>
                    )}

                    {tab === 'params' && (
                        <div className="flex flex-col gap-4">
                            {runtimeLoading && <LoadingState size="sm" label="Loading live runtime configuration" />}
                            {runtimeError && <FormError message={runtimeError} />}
                            {!runtimeLoading && !runtimeError && currentRoleWorkload && (
                                <>
                                    {workloads.length > 1 && (
                                        <div className="flex flex-wrap items-center gap-2">
                                            <span className="text-xs font-medium text-theme-muted">Workload role:</span>
                                            {workloads.map((item) => (
                                                <Button
                                                    key={item.role}
                                                    type="button"
                                                    size="xs"
                                                    variant={currentRoleWorkload.role === item.role ? 'primary' : 'secondary'}
                                                    onClick={() => setActiveRole(item.role)}
                                                >
                                                    {item.role === 'prefill' ? 'Prefill' : 'Decode'} ({item.name})
                                                </Button>
                                            ))}
                                        </div>
                                    )}

                                    <div className="space-y-2">
                                        <div className="flex items-center justify-between">
                                            <Label>Startup arguments (vLLM / container args)</Label>
                                            <Button
                                                type="button"
                                                size="xs"
                                                variant="secondary"
                                                disabled={busy}
                                                onClick={() => updateRole(currentRoleWorkload.role, (item) => ({ ...item, args: [...item.args, ''] }))}
                                            >
                                                <Plus size={12} /> Add argument
                                            </Button>
                                        </div>
                                        {currentRoleWorkload.args.length === 0 ? (
                                            <p className="text-xs text-theme-muted">No explicit startup arguments.</p>
                                        ) : (
                                            <div className="max-h-48 space-y-2 overflow-y-auto pr-1">
                                                {currentRoleWorkload.args.map((arg, index) => (
                                                    <div key={index} className="flex items-center gap-2">
                                                        <Input
                                                            aria-label={`Argument ${index + 1}`}
                                                            className="font-mono text-xs"
                                                            value={arg}
                                                            disabled={busy}
                                                            placeholder="--max-model-len=16384"
                                                            onChange={(event) => updateRole(currentRoleWorkload.role, (item) => ({
                                                                ...item,
                                                                args: item.args.map((v, i) => (i === index ? event.target.value : v)),
                                                            }))}
                                                        />
                                                        <Button
                                                            type="button"
                                                            size="icon"
                                                            variant="ghost"
                                                            disabled={busy}
                                                            aria-label={`Remove argument ${index + 1}`}
                                                            onClick={() => updateRole(currentRoleWorkload.role, (item) => ({
                                                                ...item,
                                                                args: item.args.filter((_, i) => i !== index),
                                                            }))}
                                                        >
                                                            <Trash2 size={14} />
                                                        </Button>
                                                    </div>
                                                ))}
                                            </div>
                                        )}
                                    </div>

                                    <div className="space-y-2">
                                        <div className="flex items-center justify-between">
                                            <Label>Environment variables</Label>
                                            <Button
                                                type="button"
                                                size="xs"
                                                variant="secondary"
                                                disabled={busy}
                                                onClick={() => updateRole(currentRoleWorkload.role, (item) => ({
                                                    ...item,
                                                    env: [...item.env, { name: '', value: '' }],
                                                }))}
                                            >
                                                <Plus size={12} /> Add variable
                                            </Button>
                                        </div>
                                        {currentRoleWorkload.env.length === 0 ? (
                                            <p className="text-xs text-theme-muted">No literal environment variables configured.</p>
                                        ) : (
                                            <div className="max-h-48 space-y-2 overflow-y-auto pr-1">
                                                {currentRoleWorkload.env.map((entry, index) => (
                                                    <div key={index} className="grid grid-cols-[minmax(0,1fr)_minmax(0,1.2fr)_auto] items-center gap-2">
                                                        <Input
                                                            aria-label={`Environment variable name ${index + 1}`}
                                                            className="font-mono text-xs"
                                                            value={entry.name}
                                                            disabled={busy}
                                                            placeholder="VLLM_LOGGING_LEVEL"
                                                            onChange={(event) => updateRole(currentRoleWorkload.role, (item) => ({
                                                                ...item,
                                                                env: item.env.map((v, i) => (i === index ? { ...v, name: event.target.value } : v)),
                                                            }))}
                                                        />
                                                        <Input
                                                            aria-label={`Environment variable value ${index + 1}`}
                                                            className="font-mono text-xs"
                                                            value={entry.value}
                                                            disabled={busy}
                                                            placeholder="INFO"
                                                            onChange={(event) => updateRole(currentRoleWorkload.role, (item) => ({
                                                                ...item,
                                                                env: item.env.map((v, i) => (i === index ? { ...v, value: event.target.value } : v)),
                                                            }))}
                                                        />
                                                        <Button
                                                            type="button"
                                                            size="icon"
                                                            variant="ghost"
                                                            disabled={busy}
                                                            aria-label={`Remove environment variable ${index + 1}`}
                                                            onClick={() => updateRole(currentRoleWorkload.role, (item) => ({
                                                                ...item,
                                                                env: item.env.filter((_, i) => i !== index),
                                                            }))}
                                                        >
                                                            <Trash2 size={14} />
                                                        </Button>
                                                    </div>
                                                ))}
                                            </div>
                                        )}
                                        {currentRoleWorkload.protected_env_names.length > 0 && (
                                            <p className="text-xs text-theme-muted">
                                                Protected secret / fieldRef variables preserved automatically:{' '}
                                                <span className="font-mono">{currentRoleWorkload.protected_env_names.join(', ')}</span>
                                            </p>
                                        )}
                                    </div>
                                </>
                            )}
                        </div>
                    )}

                    {tab === 'scaling' && (
                        <div className="flex flex-col gap-4">
                            {runtimeLoading && <LoadingState size="sm" label="Loading live topology" />}
                            {runtimeError && <FormError message={runtimeError} />}
                            {!runtimeLoading && !runtimeError && workloads.length > 0 && (
                                <>
                                    <div className="space-y-3">
                                        {workloads.map((item) => (
                                            <div key={item.role} className="space-y-3 rounded-lg border border-theme-border p-3">
                                                <div className="flex items-center justify-between">
                                                    <span className="text-sm font-semibold capitalize">{item.role} workload</span>
                                                    <Badge size="xs" tone="neutral">{item.kind}/{item.name}</Badge>
                                                </div>
                                                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                                                    <div>
                                                        <Label htmlFor={`edit-replicas-${item.role}`}>Replicas{item.slices > 1 ? ' / slice' : ''}</Label>
                                                        <Input
                                                            id={`edit-replicas-${item.role}`}
                                                            type="number"
                                                            min="1"
                                                            max="100"
                                                            value={item.replicas}
                                                            disabled={busy}
                                                            onChange={(event) => updateRole(item.role, (w) => ({ ...w, replicas: event.target.value }))}
                                                        />
                                                    </div>
                                                    <div>
                                                        <Label htmlFor={`edit-tp-${item.role}`}>Tensor Parallelism (TP)</Label>
                                                        <Input
                                                            id={`edit-tp-${item.role}`}
                                                            type="number"
                                                            min="1"
                                                            max="64"
                                                            value={item.tensor_parallel_size}
                                                            disabled={busy}
                                                            onChange={(event) => updateRole(item.role, (w) => ({ ...w, tensor_parallel_size: event.target.value }))}
                                                        />
                                                    </div>
                                                </div>
                                            </div>
                                        ))}
                                    </div>
                                    <p className="rounded-lg border border-theme-border bg-theme-bg px-3 py-2 text-xs text-theme-muted">
                                        Total requested accelerators: <strong className="text-theme-text">{totalAccelerators}</strong>. Changing TP updates both{' '}
                                        <span className="font-mono">--tensor-parallel-size</span> and the container accelerator resource request/limit, triggering a rolling update.
                                    </p>
                                </>
                            )}
                        </div>
                    )}

                    <FormError message={runtimeValidationError || previewError || error} />
                </form>
            )}
        </Modal>
    );
}

export default EditDeploymentModal;
