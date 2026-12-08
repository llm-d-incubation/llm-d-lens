import yaml from 'js-yaml';
import { useEffect, useRef, useState } from 'react';
import { Badge, Input, Select, LoadingState } from '../../../../shared/ui/index';
import { MultiSelectDropdown } from '../../../../shared/ui/MultiSelectDropdown';
import { previewSourceComponent } from './sourceCompositionBackend';
import { applyEngineCapabilities, applyRouterCapabilities, capabilityPolicyDefaults } from '../../model/inference-designer/capabilityRendering';
import { ROLE_SPLIT_ENTITIES } from '../../model/inference-designer/capabilityCatalog';
import { nodeSourceFields, nodeRouterFields, nodeResourceKinds, nodeSuggestedParameters } from '../../model/inference-designer/nodeParameters';
import {
    sourceParameterEdit,
    toggleContainerFlag,
    upsertContainerArg,
    removeContainerArg,
    upsertContainerEnv,
    removeContainerEnv,
} from '../../model/inference-designer/sourceParameters';
import { routerParameterDocument } from '../../model/inference-designer/routerParameters';
import { InferenceParameterField, ParameterGroups } from './InferenceParameterField';
import { InferenceParameterInput } from './InferenceParameterInput';
import { InferenceRouterParameters } from './InferenceRouterParameters';
import { supportedVariantValues } from '../../model/inference-designer/capabilityIntent';

const IGNORED_SELECTOR_KEYS = new Set(['ACCELERATOR_TYPE', 'MONITORING', 'MODEL', 'MODEL_NAME', 'NAMESPACE']);
const IGNORED_TEXT_KEYS = new Set([
    ...IGNORED_SELECTOR_KEYS,
    'REPO_ROOT', 'HF_TOKEN', 'GUIDE_NAME', 'MONITORING_VALUES', 'ACCELERATOR_VALUES', 'ACCELERATOR',
    'BRANCH', 'CURL_TEST_IMAGE', 'BENCHMARK_REF', 'HARNESS', 'WORKLOAD',
    'ROUTER_VALUES', 'ENGINE_VALUES', 'EXTRA_HELM_ARGS', 'EXTRA_ROUTER_HELM_ARGS', 'VALUES',
]);

/** Edit only the selected node's source-owned fields, without a source browser. */
export function InferenceSourceComposer({ draft, change, catalog, assetPaths = [], entity, loading, error: catalogError, controlsOnly = false, onBusyChange }) {
    const [previews, setPreviews] = useState([]), [busy, setBusy] = useState(false), [error, setError] = useState('');
    useEffect(() => { onBusyChange?.(busy); return () => onBusyChange?.(false); }, [busy, onBusyChange]);
    const latest = useRef({ draft, change, catalog });
    useEffect(() => { latest.current = { draft, change, catalog }; });
    const paths = JSON.stringify(controlsOnly ? [] : assetPaths.filter(path => catalog?.assets.some(asset => asset.path === path && asset.kind !== 'values')));
    const overrides = JSON.stringify(draft.sourcePlan?.capabilityOverrides);
    const variables = JSON.stringify(draft.sourcePlan?.variables || draft.sourceVariables);
    const choices = (draft.sourcePlan?.choices || []).filter(choice => choice.guide === entity?.guide || entity?.guide?.startsWith(`${choice.guide}/`));
    const sourceGuide = !['prefix', 'chunked', 'affinity', 'load-routing'].includes(entity?.id)
        ? catalog?.guides.find(guide => guide.id === entity?.guide)
        : null;
    const acceleratorSupport = sourceGuide?.support?.accelerators?.[draft.accelerator];
    const providerLabels = Object.fromEntries(
        (acceleratorSupport?.providers || []).map(item => [String(item.name), item.label || String(item.name)]),
    );
    const selectors = Object.entries(sourceGuide?.variables || {}).filter(([key, spec]) => spec?.values
        && !choices.some(choice => choice.key === key)
        && !IGNORED_SELECTOR_KEYS.has(key)
        && !(/^TPU_/i.test(key) && !/^tpu(?:\/|$)/i.test(draft.accelerator)))
        .map(([key, spec]) => [key, { ...spec, values: supportedVariantValues(acceleratorSupport, key, spec.values) }])
        .filter(([, spec]) => spec.values.length > 0);
    const textVariables = Object.entries(sourceGuide?.variables || {}).filter(([key, spec]) => spec
        && typeof spec === 'object'
        && !Array.isArray(spec.values)
        && !choices.some(choice => choice.key === key)
        && !IGNORED_TEXT_KEYS.has(key)
        && !(/^TPU_/i.test(key) && !/^tpu(?:\/|$)/i.test(draft.accelerator)));
    const missing = choices.some(choice => !choice.value?.length);
    useEffect(() => {
        let active = true;
        const { draft, catalog } = latest.current;
        setPreviews([]); setError('');
        if (!catalog || missing) { setBusy(false); return; }
        setBusy(true);
        Promise.all(JSON.parse(paths).map(async path => {
            const unit = draft.sourceUnits.find(item => item.path === path);
            const asset = catalog.assets.find(item => item.path === path);
            const preview = await previewSourceComponent(draft.clusterId, catalog.commit, { ...unit, namespace: draft.sourceNamespace, runtimeImage: draft.image, variables: draft.sourcePlan?.variables?.[unit?.guide || asset.guide] || {} });
            return { path, ...preview, documents: applyEngineCapabilities(preview.documents, draft.sourcePlan?.capabilityOverrides) };
        })).then(value => { if (active) { setPreviews(value); const current = latest.current.draft; const charts = value.filter(item => item.chartVersion); if (charts.some(item => current.sourceUnits.find(unit => unit.path === item.path)?.chartVersion !== item.chartVersion || current.sourceUnits.find(unit => unit.path === item.path)?.chartCommit !== item.chartCommit)) latest.current.change({ sourceUnits: current.sourceUnits.map(unit => { const chart = charts.find(item => item.path === unit.path); return chart ? { ...unit, chartVersion: chart.chartVersion, chartCommit: chart.chartCommit, values: chart.values } : unit; }) }, true, { silent: true }); } }).catch(reason => { if (active) setError(reason.message); }).finally(() => { if (active) setBusy(false); });
        return () => { active = false; };
    }, [paths, variables, overrides, missing, entity?.id, draft.clusterId, draft.sourceNamespace, draft.image, catalog?.commit]);
    const updateVariable = (choice, value) => change({ sourceVariables: { ...draft.sourceVariables, [choice.guide]: { ...draft.sourceVariables?.[choice.guide], [choice.key]: value } } });
    const routerLayers = [];
    try {
        for (const layer of draft.sourceRouter.values) {
            if (!assetPaths.includes(layer.path)) continue;
            const asset = catalog?.assets.find(item => item.path === layer.path);
            if (!asset) continue;
            const content = layer.content ?? applyRouterCapabilities(asset.content, draft.sourcePlan?.capabilityOverrides, capabilityPolicyDefaults(catalog));
            if (nodeRouterFields(routerParameterDocument(content), entity).length) routerLayers.push({ ...layer, content, keys: nodeRouterFields(routerParameterDocument(content), entity).map(field => field.key) });
        }
    } catch (reason) { if (!error) return <p role="alert">{reason.message}</p>; }
    // Later Helm values layers override earlier ones, so show each key only where it takes effect.
    const overridden = layer => routerLayers.slice(routerLayers.indexOf(layer) + 1).flatMap(item => item.keys);
    const hasRecipeControls = choices.length > 0 || selectors.length > 0 || textVariables.length > 0 || ['prefix', 'chunked'].includes(entity?.id);
    const commitPreviewDocs = (preview, nextDocs) => {
        const current = latest.current.draft;
        const unit = current.sourceUnits.find(item => item.path === preview.path);
        latest.current.change({
            sourceUnits: current.sourceUnits.map(item => item.path === preview.path ? {
                ...unit,
                chartVersion: preview.chartVersion ?? unit.chartVersion,
                chartCommit: preview.chartCommit ?? unit.chartCommit,
                replacementContent: nextDocs.map(doc => yaml.dump(doc, { noRefs: true, lineWidth: -1 })).join('---\n'),
                edits: [],
            } : item),
        });
        setPreviews(currentPreviews => currentPreviews.map(item => item.path === preview.path ? { ...preview, documents: nextDocs } : item));
        setError('');
    };
    return <section className="space-y-4" aria-label="Node parameters">
        {hasRecipeControls && (
            <div className="space-y-3">
                <p className="border-b border-theme-border pb-1.5 text-xs font-semibold text-theme-text">Recipe options</p>
                {entity?.id === 'transfer' && choices.length > 0 && <p className="text-xs text-theme-muted">Source variant for both Prefill and Decode.</p>}
                {choices.map(choice => (
                    <label className="block space-y-1 text-sm font-medium text-theme-text" key={choice.key}>
                        <span>{choice.label}</span>
                        {choice.multiple
                            ? <MultiSelectDropdown label={choice.label} options={choice.options.map(option => option.value)} selected={new Set(choice.value || [])} formatLabel={id => choice.options.find(option => option.value === id)?.label || id} inlineMenu onChange={id => change({ guideChoices: { ...draft.guideChoices, [choice.guide]: !id ? [] : choice.value.includes(id) ? choice.value.filter(value => value !== id) : [...choice.value, id] } })} />
                            : <Select aria-label={choice.label} value={choice.value} onChange={event => updateVariable(choice, event.target.value)}><option value="">Select {choice.label.toLowerCase()}</option>{choice.options.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}</Select>}
                    </label>
                ))}
                {selectors.map(([key, spec]) => {
                    const label = key.replace(/_/g, ' ');
                    const formatOption = value => (key === 'INFRA_PROVIDER' && providerLabels[value] ? `${providerLabels[value]} (${value})` : value);
                    if (spec.values.length === 1) {
                        const onlyValue = spec.values[0];
                        return (
                            <div className="flex items-center justify-between gap-2 rounded-lg border border-theme-border bg-theme-bg/60 px-3 py-2 text-xs" key={key} aria-label={label}>
                                <span className="font-medium text-theme-muted">{label}</span>
                                <Badge size="xs" tone="neutral">{formatOption(onlyValue)}</Badge>
                            </div>
                        );
                    }
                    return (
                        <label className="block space-y-1 text-sm font-medium text-theme-text" key={key}>
                            <span>{label}</span>
                            <Select aria-label={label} value={draft.sourcePlan?.variables?.[entity.guide]?.[key] ?? draft.sourceVariables?.[entity.guide]?.[key] ?? spec.default ?? ''} onChange={event => updateVariable({ guide: entity.guide, key }, event.target.value)}>
                                {spec.values.map(value => <option key={value} value={value}>{formatOption(value)}</option>)}
                            </Select>
                        </label>
                    );
                })}
                {textVariables.map(([key, spec]) => {
                    const label = key.replace(/_/g, ' ');
                    const currentValue = draft.sourceVariables?.[entity.guide]?.[key] ?? draft.sourcePlan?.variables?.[entity.guide]?.[key] ?? spec.default ?? '';
                    return (
                        <label className="block space-y-1 text-sm font-medium text-theme-text" key={key}>
                            <span>{label}</span>
                            <Input
                                aria-label={label}
                                placeholder={spec.default ? String(spec.default) : 'Guide default'}
                                value={String(currentValue)}
                                onChange={event => updateVariable({ guide: entity.guide, key }, event.target.value)}
                            />
                            {spec.comment && <span className="block text-xs font-normal text-theme-muted">{spec.comment}</span>}
                        </label>
                    );
                })}
                {['prefix', 'chunked'].includes(entity?.id) && (
                    <label className="block space-y-1 text-sm font-medium text-theme-text">
                        <span>{entity.label}</span>
                        <Select aria-label={entity.label} value={draft.capabilityOverrides?.[entity.id] === undefined ? '' : String(draft.capabilityOverrides[entity.id])} onChange={event => { const nextOverrides = { ...draft.capabilityOverrides }; if (event.target.value === '') delete nextOverrides[entity.id]; else nextOverrides[entity.id] = event.target.value === 'true'; change({ capabilityOverrides: nextOverrides }); }}><option value="">Source default</option><option value="true">Enabled</option><option value="false">Disabled</option></Select>
                    </label>
                )}
            </div>
        )}
        {(busy || loading) && <LoadingState size="sm" label="Loading node parameters" />}
        {(error || catalogError) && <p role="alert" className="text-sm text-rose-600 dark:text-rose-400">{error || catalogError}</p>}
        {missing && <p className="text-sm text-theme-muted">Select the required options above to load this optimization's parameters.</p>}
        {routerLayers.map(layer => <InferenceRouterParameters key={layer.path} entity={entity} embedded hiddenKeys={overridden(layer)} draft={{ routerValues: layer.content }} change={patch => change({ sourceRouter: { ...draft.sourceRouter, values: draft.sourceRouter.values.map(item => item.path === layer.path ? { ...item, content: patch.routerValues } : item) } })} onError={setError} />)}
        {previews.map(preview => {
            const previewFields = nodeSourceFields(preview.documents, entity).filter(field => !field.readOnly);
            const previewSuggestions = nodeSuggestedParameters(preview.documents, entity);
            if (!previewFields.length && !previewSuggestions.targets.length) return null;
            return (
                <ParameterGroups
                    key={preview.path}
                    fields={previewFields}
                    searchLabel="Find a parameter"
                    allowRoleSplit={ROLE_SPLIT_ENTITIES.has(entity?.id)}
                    suggestions={previewSuggestions}
                    onAddArg={(target, flag, value) => commitPreviewDocs(preview, upsertContainerArg(preview.documents, target, flag, value))}
                    onAddEnv={(target, name, value) => commitPreviewDocs(preview, upsertContainerEnv(preview.documents, target, name, value))}
                    render={field => (
                        <InferenceParameterField
                            key={field.key}
                            field={field}
                            onRemove={field.removable ? targetField => {
                                try {
                                    if (targetField.flag && targetField.target) commitPreviewDocs(preview, removeContainerArg(preview.documents, targetField.target, targetField.flag));
                                    else if (targetField.envName && targetField.target) commitPreviewDocs(preview, removeContainerEnv(preview.documents, targetField.target, targetField.envName));
                                } catch (reason) { setError(reason.message); }
                            } : undefined}
                        >
                            <InferenceParameterInput
                                key={JSON.stringify([field.key, field.value])}
                                leaf={field}
                                onCommit={raw => {
                                    try {
                                        if (field.isFlagToggle && field.target) {
                                            commitPreviewDocs(preview, toggleContainerFlag(preview.documents, field.target, field.positiveFlag, field.negativeFlag, raw === 'true'));
                                            return;
                                        }
                                        const edit = sourceParameterEdit(field, field.encode ? field.encode(raw) : raw);
                                        const documents = structuredClone(preview.documents);
                                        let owner = documents;
                                        for (const key of edit.path.slice(0, -1)) owner = owner[key];
                                        owner[edit.path.at(-1)] = edit.value;
                                        commitPreviewDocs(preview, documents);
                                    } catch (reason) { setError(reason.message); }
                                }}
                            />
                        </InferenceParameterField>
                    )}
                />
            );
        })}
        {(!controlsOnly || nodeResourceKinds(entity)?.[0] === 'values') && !busy && !loading && !missing && !error && !catalogError && !routerLayers.length && !previews.some(preview => nodeSourceFields(preview.documents, entity).some(field => !field.readOnly) || nodeSuggestedParameters(preview.documents, entity).targets.length > 0) && !['prefix', 'chunked'].includes(entity?.id) && <p className="text-sm text-theme-muted">This optimization inherits its built-in defaults; the selected source declares no explicit tuning values for it. Full deployment editing is available in Review &amp; deploy → YAML.</p>}
    </section>;
}
