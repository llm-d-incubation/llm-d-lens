import { useId, useState } from 'react';
import { Input, Select, Textarea, ToggleGroup } from '../../../../shared/ui/index';
import { cn } from '../../../../shared/lib/cn';

function BooleanSwitch({ checked, label, onChange }) {
    return (
        <button
            type="button"
            role="switch"
            aria-checked={checked}
            aria-label={label}
            onClick={() => onChange(!checked)}
            className="inline-flex items-center gap-2.5 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-500/40 rounded-lg py-0.5"
        >
            <span
                className={cn(
                    'relative inline-flex h-5 w-9 shrink-0 items-center rounded-full border transition-colors',
                    checked
                        ? 'border-emerald-600 bg-emerald-600 dark:border-emerald-500 dark:bg-emerald-500'
                        : 'border-slate-300 bg-slate-200 dark:border-slate-600 dark:bg-slate-700',
                )}
            >
                <span
                    className={cn(
                        'inline-block h-3.5 w-3.5 rounded-full bg-white shadow-sm transition-transform',
                        checked ? 'translate-x-4' : 'translate-x-0.5',
                    )}
                />
            </span>
            <span className="text-xs font-medium text-theme-text">{checked ? 'Enabled' : 'Disabled'}</span>
        </button>
    );
}

function tryParseJsonObject(raw) {
    if (typeof raw !== 'string') return null;
    try {
        const parsed = JSON.parse(raw);
        return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : null;
    } catch {
        return null;
    }
}

function JsonParameterEditor({ leaf, onCommit }) {
    const parsed = tryParseJsonObject(String(leaf.value));
    const [mode, setMode] = useState(parsed ? 'form' : 'raw');
    const [rawText, setRawText] = useState(String(leaf.value));
    const [localError, setLocalError] = useState('');

    const commitRaw = next => {
        if (next === String(leaf.value)) return;
        try {
            JSON.parse(next);
            setLocalError('');
            onCommit(next);
        } catch {
            setLocalError('Enter valid JSON.');
        }
    };

    const commitKey = (key, nextVal) => {
        if (!parsed) return;
        const nextObj = { ...parsed };
        if (nextVal === '' || nextVal === undefined) delete nextObj[key];
        else nextObj[key] = nextVal;
        const serialized = JSON.stringify(nextObj);
        setRawText(serialized);
        setLocalError('');
        onCommit(serialized);
    };

    const listBaseId = useId();
    const knownSpecs = leaf.jsonFields || [];
    const knownKeys = new Set(knownSpecs.map(item => item.key));
    const extraKeys = parsed
        ? Object.entries(parsed)
            .filter(([key, val]) => !knownKeys.has(key) && ['string', 'number', 'boolean'].includes(typeof val))
            .map(([key, val]) => ({
                key,
                label: key.replace(/_/g, ' ').replace(/^./, c => c.toUpperCase()),
                inputType: typeof val === 'boolean' ? 'boolean' : typeof val === 'number' ? 'number' : 'text',
            }))
        : [];
    const nestedKeys = parsed
        ? Object.entries(parsed)
            .filter(([, val]) => val && typeof val === 'object')
            .map(([key]) => key)
        : [];
    const fields = [...knownSpecs, ...extraKeys];

    return (
        <div className="space-y-2">
            {parsed && (
                <div className="flex justify-end">
                    <ToggleGroup
                        size="xs"
                        value={mode}
                        onChange={nextMode => { setMode(nextMode); setLocalError(''); }}
                        options={[
                            { value: 'form', label: 'Structured' },
                            { value: 'raw', label: 'Raw JSON' },
                        ]}
                    />
                </div>
            )}
            {mode === 'form' && parsed ? (
                <div className="grid gap-3 border-l-2 border-theme-border pl-3 py-1 sm:grid-cols-2">
                    {fields.map(spec => {
                        const current = parsed[spec.key];
                        if (spec.inputType === 'boolean') {
                            return (
                                <div key={spec.key} className="flex flex-col justify-between gap-1">
                                    <span className="text-xs font-medium text-theme-muted">{spec.label}</span>
                                    <BooleanSwitch checked={Boolean(current)} label={spec.label} onChange={next => commitKey(spec.key, next)} />
                                </div>
                            );
                        }
                        if (spec.inputType === 'select' && spec.options?.length) {
                            const opts = current && !spec.options.includes(String(current)) ? [String(current), ...spec.options] : spec.options;
                            return (
                                <label key={spec.key} className="block space-y-1 text-xs font-medium text-theme-muted">
                                    <span>{spec.label}</span>
                                    <Select aria-label={spec.label} value={current == null ? '' : String(current)} onChange={event => commitKey(spec.key, event.target.value)}>
                                        <option value="">Default</option>
                                        {opts.map(opt => <option key={opt} value={opt}>{opt}</option>)}
                                    </Select>
                                </label>
                            );
                        }
                        const isNum = spec.inputType === 'number' || spec.inputType === 'integer';
                        const datalistId = spec.suggestions?.length ? `${listBaseId}-${spec.key}` : undefined;
                        return (
                            <label key={spec.key} className="block space-y-1 text-xs font-medium text-theme-muted">
                                <span>{spec.label}</span>
                                <Input
                                    aria-label={spec.label}
                                    type={isNum ? 'number' : 'text'}
                                    list={datalistId}
                                    min={spec.min}
                                    max={spec.max}
                                    step={spec.inputType === 'integer' ? 1 : 'any'}
                                    defaultValue={current == null ? '' : String(current)}
                                    key={`${spec.key}:${String(current ?? '')}`}
                                    placeholder="Default"
                                    onBlur={event => {
                                        const raw = event.target.value.trim();
                                        if (!raw) { commitKey(spec.key, ''); return; }
                                        if (isNum) {
                                            const num = Number(raw);
                                            if (!Number.isFinite(num)) { setLocalError(`${spec.label} must be a number.`); return; }
                                            commitKey(spec.key, num);
                                        } else {
                                            commitKey(spec.key, raw);
                                        }
                                    }}
                                />
                                {datalistId && (
                                    <datalist id={datalistId}>
                                        {spec.suggestions.map(opt => <option key={opt} value={opt} />)}
                                    </datalist>
                                )}
                            </label>
                        );
                    })}
                    {nestedKeys.length > 0 && (
                        <p className="text-[11px] text-theme-muted sm:col-span-2">
                            Nested fields ({nestedKeys.join(', ')}) are preserved automatically; switch to Raw JSON to edit them directly.
                        </p>
                    )}
                </div>
            ) : (
                <Textarea
                    aria-label={leaf.title || leaf.key}
                    rows={4}
                    value={rawText}
                    error={Boolean(localError)}
                    onChange={event => { setRawText(event.target.value); setLocalError(''); }}
                    onBlur={() => commitRaw(rawText)}
                />
            )}
            {localError && <p role="alert" className="text-xs text-rose-600 dark:text-rose-400">{localError}</p>}
        </div>
    );
}

export function InferenceParameterInput({ leaf, onCommit }) {
    const datalistId = useId();
    const [value, setValue] = useState(String(leaf.value));
    const [localError, setLocalError] = useState('');
    const controlType = leaf.inputType || leaf.type;

    const validateAndCommit = next => {
        if (next === String(leaf.value)) { setLocalError(''); return; }
        if (controlType === 'integer' || controlType === 'number') {
            const num = Number(next);
            if (!String(next).trim() || !Number.isFinite(num)) {
                setLocalError('Enter a valid number.');
                setValue(String(leaf.value));
                return;
            }
            if (controlType === 'integer' && !Number.isInteger(num)) {
                setLocalError('Enter a whole number.');
                setValue(String(leaf.value));
                return;
            }
            if (leaf.min != null && num < leaf.min) {
                setLocalError(`Must be at least ${leaf.min}.`);
                setValue(String(leaf.value));
                return;
            }
            if (leaf.max != null && num > leaf.max) {
                setLocalError(`Must be at most ${leaf.max}.`);
                setValue(String(leaf.value));
                return;
            }
        }
        setLocalError('');
        try {
            onCommit(next);
        } finally {
            setValue(String(leaf.value));
        }
    };

    if (leaf.readOnly) return <span className="text-xs text-theme-muted">{String(leaf.value)}</span>;

    if (controlType === 'boolean') {
        const checked = leaf.value === true || String(leaf.value).toLowerCase() === 'true';
        return <BooleanSwitch checked={checked} label={leaf.title || leaf.key} onChange={next => onCommit(String(next))} />;
    }

    if (controlType === 'json') {
        return <JsonParameterEditor leaf={leaf} onCommit={onCommit} />;
    }

    if (controlType === 'select' && Array.isArray(leaf.options) && leaf.options.length > 0) {
        const current = String(leaf.value);
        const options = leaf.options.includes(current) ? leaf.options : [current, ...leaf.options];
        return (
            <Select aria-label={leaf.title || leaf.key} value={current} onChange={event => validateAndCommit(event.target.value)}>
                {options.map(option => <option key={option} value={option}>{option}</option>)}
            </Select>
        );
    }

    if (String(leaf.value).includes('\n') || String(leaf.value).length > 140) {
        return (
            <Textarea
                aria-label={leaf.title || leaf.key}
                rows={4}
                value={value}
                onChange={event => setValue(event.target.value)}
                onBlur={() => validateAndCommit(value)}
            />
        );
    }

    const isNumeric = controlType === 'integer' || controlType === 'number';
    const hasSuggestions = Array.isArray(leaf.suggestions) && leaf.suggestions.length > 0;
    return (
        <div className="space-y-1">
            <div className="relative flex items-center">
                <Input
                    aria-label={leaf.title || leaf.key}
                    type={isNumeric ? 'number' : 'text'}
                    list={hasSuggestions ? datalistId : undefined}
                    min={isNumeric ? leaf.min : undefined}
                    max={isNumeric ? leaf.max : undefined}
                    step={isNumeric ? (leaf.step ?? (controlType === 'integer' ? 1 : 'any')) : undefined}
                    value={value}
                    error={Boolean(localError)}
                    className={cn(leaf.unit && 'pr-16')}
                    onChange={event => { setValue(event.target.value); setLocalError(''); }}
                    onBlur={() => validateAndCommit(value)}
                />
                {hasSuggestions && (
                    <datalist id={datalistId}>
                        {leaf.suggestions.map(opt => <option key={opt} value={opt} />)}
                    </datalist>
                )}
                {leaf.unit && (
                    <span className="pointer-events-none absolute right-3 text-xs text-theme-muted">{leaf.unit}</span>
                )}
            </div>
            {localError && <p role="alert" className="text-xs text-rose-600 dark:text-rose-400">{localError}</p>}
        </div>
    );
}
