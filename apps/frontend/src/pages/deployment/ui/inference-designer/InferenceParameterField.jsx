import { useState } from 'react';
import { ChevronDown, Plus, Search, Trash2 } from 'lucide-react';
import { Badge, Button, Input, Select, ToggleGroup } from '../../../../shared/ui/index';

function compactSourceTag(field) {
    const raw = field.sourceKey || field.key || '';
    if (raw.startsWith('--') || /^[A-Z][A-Z0-9_]+$/.test(raw)) return raw;
    const parts = raw.split(' · ');
    if (parts.length > 1) return parts.at(-1);
    return raw.length > 36 ? `…${raw.slice(-34)}` : raw;
}

/** A source-owned parameter with clear labeling, contextual help, and optional removal. */
export function InferenceParameterField({ field, onRemove, children }) {
    const tag = compactSourceTag(field);
    return (
        <div className="inference-owned-field">
            <div className="inference-owned-field-header">
                <div className="inference-owned-field-label">
                    <strong title={field.title}>{field.title}</strong>
                    {field.role && <Badge size="xs" tone={field.role === 'prefill' ? 'info' : 'violet'}>{field.role}</Badge>}
                    {tag && <code className="inference-owned-field-tag" title={field.sourceKey || field.key}>{tag}</code>}
                </div>
                {field.removable && onRemove && (
                    <Button
                        size="icon"
                        variant="ghost"
                        aria-label={`Remove ${field.title}`}
                        title={`Remove ${field.sourceKey || field.title}`}
                        onClick={() => onRemove(field)}
                        className="h-6 w-6 shrink-0 text-theme-muted hover:text-rose-600 dark:hover:text-rose-400"
                    >
                        <Trash2 size={13} aria-hidden="true" />
                    </Button>
                )}
            </div>
            {field.hint && <p className="inference-owned-field-help">{field.hint}</p>}
            <div className="inference-owned-field-control">{children}</div>
        </div>
    );
}

function AddParameterPanel({ suggestions, activeRole, onAddArg, onAddEnv }) {
    const targets = suggestions?.targets || [];
    const matchingTargets = activeRole && activeRole !== 'all'
        ? targets.filter(target => target.role === activeRole)
        : targets;
    const effectiveTargets = matchingTargets.length ? matchingTargets : targets;

    const [openMode, setOpenMode] = useState(null); // null | 'arg' | 'env'
    const [targetId, setTargetId] = useState('');
    const [flagName, setFlagName] = useState('');
    const [flagValue, setFlagValue] = useState('');
    const [envName, setEnvName] = useState('');
    const [envValue, setEnvValue] = useState('');
    const [localError, setLocalError] = useState('');

    if (!targets.length || (!onAddArg && !onAddEnv)) return null;

    const selectedTarget = effectiveTargets.find(item => item.id === targetId) || effectiveTargets[0];
    const suggestedFlags = suggestions.flags || [];
    const suggestedEnvs = suggestions.envs || [];
    const canAddArg = Boolean(onAddArg && suggestedFlags.length > 0);
    const canAddEnv = Boolean(onAddEnv && suggestedEnvs.length > 0);
    if (!canAddArg && !canAddEnv) return null;

    const submitArg = () => {
        try {
            const cleanFlag = flagName.trim();
            if (suggestions.acceptsKey && !suggestions.acceptsKey(cleanFlag)) {
                setLocalError(`${cleanFlag} belongs to another stage. Edit it under Compute configuration or Review & deploy → YAML.`);
                return;
            }
            onAddArg(selectedTarget, cleanFlag, flagValue);
            setFlagName('');
            setFlagValue('');
            setLocalError('');
            setOpenMode(null);
        } catch (reason) {
            setLocalError(reason.message);
        }
    };

    const submitEnv = () => {
        try {
            const cleanName = envName.trim();
            if (suggestions.acceptsKey && !suggestions.acceptsKey(cleanName)) {
                setLocalError(`${cleanName} belongs to another stage. Edit it under Compute configuration or Review & deploy → YAML.`);
                return;
            }
            onAddEnv(selectedTarget, cleanName, envValue);
            setEnvName('');
            setEnvValue('');
            setLocalError('');
            setOpenMode(null);
        } catch (reason) {
            setLocalError(reason.message);
        }
    };

    return (
        <div className="space-y-2 pt-1">
            <div className="flex flex-wrap items-center gap-2">
                {canAddArg && (
                    <Button
                        size="xs"
                        variant={openMode === 'arg' ? 'primary' : 'secondary'}
                        onClick={() => { setOpenMode(current => current === 'arg' ? null : 'arg'); setLocalError(''); }}
                    >
                        <Plus size={13} aria-hidden="true" />Add parameter
                    </Button>
                )}
                {canAddEnv && (
                    <Button
                        size="xs"
                        variant={openMode === 'env' ? 'primary' : 'secondary'}
                        onClick={() => { setOpenMode(current => current === 'env' ? null : 'env'); setLocalError(''); }}
                    >
                        <Plus size={13} aria-hidden="true" />Add env var
                    </Button>
                )}
            </div>
            {openMode === 'arg' && (
                <div className="space-y-2.5 rounded-lg bg-theme-bg/70 p-3">
                    {effectiveTargets.length > 1 && (
                        <label className="block space-y-1 text-xs font-medium text-theme-muted">
                            <span>Target container</span>
                            <Select aria-label="Target container" value={selectedTarget.id} onChange={event => setTargetId(event.target.value)}>
                                {effectiveTargets.map(target => <option key={target.id} value={target.id}>{target.label}</option>)}
                            </Select>
                        </label>
                    )}
                    {suggestedFlags.length > 0 && (
                        <label className="block space-y-1 text-xs font-medium text-theme-muted">
                            <span>Recommended parameters</span>
                            <Select
                                aria-label="Recommended parameters"
                                value={suggestedFlags.some(item => item.flag === flagName) ? flagName : ''}
                                onChange={event => {
                                    const picked = suggestedFlags.find(item => item.flag === event.target.value);
                                    if (!picked) return;
                                    setFlagName(picked.flag);
                                    setFlagValue(picked.flagToggle ? '' : String(picked.defaultValue ?? ''));
                                    setLocalError('');
                                }}
                            >
                                <option value="">Choose a recommended parameter or type a custom flag…</option>
                                {suggestedFlags.map(item => (
                                    <option key={item.flag} value={item.flag}>{item.label} ({item.flag})</option>
                                ))}
                            </Select>
                        </label>
                    )}
                    <div className="grid gap-2 sm:grid-cols-2">
                        <label className="block space-y-1 text-xs font-medium text-theme-muted">
                            <span>Flag</span>
                            <Input aria-label="Parameter flag" placeholder="--max-num-seqs" value={flagName} onChange={event => { setFlagName(event.target.value); setLocalError(''); }} />
                        </label>
                        <label className="block space-y-1 text-xs font-medium text-theme-muted">
                            <span>Value (leave empty for boolean flag)</span>
                            <Input aria-label="Parameter value" placeholder="256" value={flagValue} onChange={event => { setFlagValue(event.target.value); setLocalError(''); }} />
                        </label>
                    </div>
                    {localError && <p role="alert" className="text-xs text-rose-600 dark:text-rose-400">{localError}</p>}
                    <div className="flex justify-end gap-2">
                        <Button size="xs" variant="ghost" onClick={() => setOpenMode(null)}>Cancel</Button>
                        <Button size="xs" disabled={!flagName.trim()} onClick={submitArg}>Add parameter</Button>
                    </div>
                </div>
            )}
            {openMode === 'env' && (
                <div className="space-y-2.5 rounded-lg bg-theme-bg/70 p-3">
                    {effectiveTargets.length > 1 && (
                        <label className="block space-y-1 text-xs font-medium text-theme-muted">
                            <span>Target container</span>
                            <Select aria-label="Target container" value={selectedTarget.id} onChange={event => setTargetId(event.target.value)}>
                                {effectiveTargets.map(target => <option key={target.id} value={target.id}>{target.label}</option>)}
                            </Select>
                        </label>
                    )}
                    {suggestedEnvs.length > 0 && (
                        <label className="block space-y-1 text-xs font-medium text-theme-muted">
                            <span>Recommended environment variables</span>
                            <Select
                                aria-label="Recommended environment variables"
                                value={suggestedEnvs.some(item => item.name === envName) ? envName : ''}
                                onChange={event => {
                                    const picked = suggestedEnvs.find(item => item.name === event.target.value);
                                    if (!picked) return;
                                    setEnvName(picked.name);
                                    setEnvValue(String(picked.defaultValue ?? ''));
                                    setLocalError('');
                                }}
                            >
                                <option value="">Choose a recommended variable or type a custom name…</option>
                                {suggestedEnvs.map(item => (
                                    <option key={item.name} value={item.name}>{item.label} ({item.name})</option>
                                ))}
                            </Select>
                        </label>
                    )}
                    <div className="grid gap-2 sm:grid-cols-2">
                        <label className="block space-y-1 text-xs font-medium text-theme-muted">
                            <span>Name</span>
                            <Input aria-label="Environment variable name" placeholder="UCX_TLS" value={envName} onChange={event => { setEnvName(event.target.value); setLocalError(''); }} />
                        </label>
                        <label className="block space-y-1 text-xs font-medium text-theme-muted">
                            <span>Value</span>
                            <Input aria-label="Environment variable value" placeholder="rc,ud,sm,self" value={envValue} onChange={event => { setEnvValue(event.target.value); setLocalError(''); }} />
                        </label>
                    </div>
                    {localError && <p role="alert" className="text-xs text-rose-600 dark:text-rose-400">{localError}</p>}
                    <div className="flex justify-end gap-2">
                        <Button size="xs" variant="ghost" onClick={() => setOpenMode(null)}>Cancel</Button>
                        <Button size="xs" disabled={!envName.trim()} onClick={submitEnv}>Add env var</Button>
                    </div>
                </div>
            )}
        </div>
    );
}

/** Group parameter lists by semantic section with optional role filtering and quick-add controls. */
export function ParameterGroups({ fields, render, searchLabel = 'Find a parameter', allowRoleSplit = false, suggestions, onAddArg, onAddEnv }) {
    const [query, setQuery] = useState('');
    const [roleFilter, setRoleFilter] = useState('all');
    const roles = [...new Set(fields.map(field => field.role).filter(Boolean))];
    const hasMultiRole = allowRoleSplit && roles.includes('prefill') && roles.includes('decode');
    const effectiveRole = hasMultiRole ? roleFilter : 'all';

    const visible = fields.filter(field => {
        if (effectiveRole !== 'all' && field.role && field.role !== effectiveRole) return false;
        if (!query) return true;
        return `${field.title || ''} ${field.section || ''} ${field.sourceKey || field.key} ${field.hint || ''}`.toLowerCase().includes(query.toLowerCase());
    });
    const sections = [...new Set(visible.map(field => field.section || 'Parameters'))];

    return (
        <div className="space-y-3">
            {(hasMultiRole || fields.length > 6) && (
                <div className="flex flex-wrap items-center justify-between gap-2">
                    {hasMultiRole && (
                        <ToggleGroup
                            size="xs"
                            value={effectiveRole}
                            onChange={setRoleFilter}
                            options={[
                                { value: 'all', label: 'All roles' },
                                { value: 'prefill', label: 'Prefill' },
                                { value: 'decode', label: 'Decode' },
                            ]}
                        />
                    )}
                    {fields.length > 6 && (
                        <div className="min-w-[180px] flex-1">
                            <Input
                                icon={Search}
                                aria-label={searchLabel}
                                placeholder={searchLabel}
                                value={query}
                                onChange={event => setQuery(event.target.value)}
                            />
                        </div>
                    )}
                </div>
            )}
            {sections.map(section => {
                const members = visible.filter(field => (field.section || 'Parameters') === section);
                return (
                    <details key={section} className="inference-parameter-group" open>
                        <summary>
                            <span className="inline-flex items-center gap-1.5">
                                <ChevronDown size={14} className="inference-parameter-chevron text-theme-muted" aria-hidden="true" />
                                <span>{section}</span>
                            </span>
                            <Badge size="xs" tone="neutral">{members.length}</Badge>
                        </summary>
                        <div className="inference-parameter-list">{members.map(render)}</div>
                    </details>
                );
            })}
            {query && !visible.length && <p className="text-xs text-theme-muted">No parameter matches “{query}”.</p>}
            <AddParameterPanel suggestions={suggestions} activeRole={effectiveRole} onAddArg={onAddArg} onAddEnv={onAddEnv} />
        </div>
    );
}
