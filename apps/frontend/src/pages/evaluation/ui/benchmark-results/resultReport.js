import { buildExplorerRuns, readResultMetric, GUIDE_EXPLORER_PROFILES } from './resultExplorer.js';

const COMMON_KEYS = ['ttft', 'itl', 'tpot', 'e2e', 'throughput', 'inputThroughput', 'requestRate', 'successRate', 'requestCount', 'successCount', 'failureCount', 'duration', 'goodput'];
const escape = (value) => String(value ?? 'Not recorded').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replace(/[\\`*_[\]{}|#]/g, '\\$&').replace(/[\r\n]+/g, ' ');
const valueText = (metric) => typeof metric.value === 'number' && Number.isFinite(metric.value) ? `${Number(metric.value.toPrecision(8))}${metric.unit ? ` ${metric.unit}` : ''}` : 'Not recorded';
const jsonBlock = (value) => {
    const json = JSON.stringify(value, (_, item) => typeof item === 'number' && !Number.isFinite(item) ? null : item, 2);
    const longest = Math.max(2, ...(json.match(/`+/g) || []).map((match) => match.length));
    const fence = '`'.repeat(longest + 1);
    return `${fence}json\n${json}\n${fence}`;
};

function metricTable(run, keys) {
    return [
        '| Metric | Value | Quality | Source | Scope | Formula / qualification |',
        '|---|---:|---|---|---|---|',
        ...keys.map((key) => {
            const metric = readResultMetric(run, key, 'p95');
            return `| ${[metric.label, valueText(metric), metric.quality, metric.source, metric.scope, [metric.formula, metric.reason].filter(Boolean).join(' · ') || '—'].map(escape).join(' | ')} |`;
        }),
    ];
}

function artifactReferences(value, prefix = '', result = []) {
    if (!value || typeof value !== 'object') return result;
    for (const [key, item] of Object.entries(value)) {
        // Gather stored references, not commands, logs or inferred output locations.
        if (/^(summary_path|output|workload_file|workload_path|specification_file|report_path|configuration_artifact_id|evaluation_run_id|deployment_run_id)$/.test(key) && typeof item === 'string') result.push([`${prefix}${key}`, item]);
        if (key === 'artifacts' || key === 'configuration_artifacts' || key === 'artifact_refs') result.push([`${prefix}${key}`, item]);
        if (['metrics', 'rate_stage_results', 'matrix_results', 'stage_metrics'].includes(key) && item && typeof item === 'object') artifactReferences(item, `${prefix}${key}.`, result);
        if (/^\d+$/.test(key) && item && typeof item === 'object') artifactReferences(item, `${prefix}${key}.`, result);
    }
    return result;
}

/** Export only source-aware metrics used by the result explorer, never legacy verdicts. */
export function buildResultReport(details, guideType) {
    const workflow = details?.workflow || {};
    const runs = buildExplorerRuns(details);
    const entries = Array.isArray(details?.cases) ? details.cases : details?.evaluation ? [{ case: details.evaluation, evaluation: details.evaluation }] : [];
    const lines = [
        `# ${escape(workflow.name || 'Benchmark evidence report')}`, '',
        `Evaluation: ${escape(workflow.id || details?.evaluation?.id)} · Status: ${escape(workflow.status || details?.evaluation?.status)}`, '',
        `Model: ${escape(workflow.model || [...new Set(runs.map((run) => typeof run.configuration.model === 'string' ? run.configuration.model : run.configuration.model?.name).filter(Boolean))].join(', ') || 'Not recorded')}`, '',
        `Created: ${escape(workflow.created_at)} · Finished: ${escape(workflow.finished_at)}`, '',
        'This report describes saved results and their collection scope. It makes no automatic causal verdict or resource-parity claim. Stage and case summaries are separate observations, not additional independent trials.', '',
        'ITL and TPOT are distinct. P95 is shown only when explicitly recorded. Missing values are not zero. SLO goodput cannot be reconstructed from aggregate latency quantiles or capacity-derived throughput.', '',
        '## Recorded results', '',
    ];
    if (!runs.length) lines.push('No saved benchmark results are available.', '');
    for (const run of runs) {
        const profile = GUIDE_EXPLORER_PROFILES[run.guide] || GUIDE_EXPLORER_PROFILES[guideType];
        const entry = entries.find((candidate) => String((candidate.case || candidate).id) === run.caseId);
        const record = entry?.case || entry || {};
        lines.push(`### ${escape(run.label)}`, '', `Result ID: ${escape(run.id)} · Case ID: ${escape(run.caseId)} · Case status: ${escape(record.status || entry?.evaluation?.status)}`, '', `Scope: ${escape(run.scopeLabel)}`, '');
        if (run.load !== null) lines.push(`Load: ${escape(run.load)} ${run.loadKind === 'rate' ? 'offered requests/s' : 'concurrent requests'}`, '');
        if (run.isl !== null || run.osl !== null) lines.push(`Input length: ${escape(run.isl)} tokens · Output length: ${escape(run.osl)} tokens`, '');
        lines.push(`Persisted telemetry window: ${run.window ? `${escape(run.window.start)} → ${escape(run.window.end)}` : 'Not recorded'}`, '');
        if (run.stage && run.window) lines.push('Stage telemetry uses persisted duration-aligned bounds; exact request timestamps and stage attribution were not independently verified.', '');
        lines.push(...metricTable(run, COMMON_KEYS), '');
        const ownForensics = run.ownForensics?.schema_version === 1 ? run.ownForensics : (!run.stage && run.caseForensics?.schema_version === 1 ? run.caseForensics : null);
        if (ownForensics?.verdict?.headline) {
            lines.push(`#### Deterministic bottleneck forensics`, '', `Primary bottleneck: ${escape(ownForensics.verdict.bottleneck)} (${escape(ownForensics.verdict.severity)}) — ${escape(ownForensics.verdict.headline)}`, '');
            if (ownForensics.stage_latency_breakdown?.e2e_components_ms) {
                lines.push('Stage latency decomposition (ms):', '', jsonBlock(ownForensics.stage_latency_breakdown), '');
            }
            for (const finding of (ownForensics.findings || [])) {
                lines.push(`- [${escape(finding.severity)}] ${escape(finding.title)}: ${escape(finding.root_cause || finding.summary)}${finding.recommendation ? ` · Action: ${escape(finding.recommendation)}` : ''}`);
            }
            if ((ownForensics.findings || []).length) lines.push('');
        }
        if (profile) {
            lines.push(`#### ${escape(profile.title)}`, '', escape(profile.question), '', escape(profile.description), '', ...metricTable(run, profile.evidenceKeys), '', 'Evidence limitations:', '', ...profile.limitations.map((item) => `- ${escape(item)}`), '');
        }
    }
    const diffComps = (details?.report?.comparisons || []).filter((c) => c?.differential_forensics && (c.differential_forensics.summary || c.differential_forensics.headline));
    if (diffComps.length) {
        lines.push('## Comparative differential forensics', '');
        for (const comp of diffComps) {
            const df = comp.differential_forensics;
            lines.push(`- ${escape(comp.guide || comp.guide_case_id)} vs ${escape(comp.baseline_type || comp.baseline_case_id)} (${escape(df.primary_driver || (df.bottleneck_shifted ? 'bottleneck_shifted' : 'comparison'))}): ${escape(df.summary || df.headline)}`);
        }
        lines.push('');
    }
    const aiDiagnoses = workflow.ai_diagnoses || details?.evaluation?.ai_diagnoses || null;
    if (aiDiagnoses && typeof aiDiagnoses === 'object' && Object.keys(aiDiagnoses).length) {
        lines.push('## Cached AI diagnoses', '');
        for (const [key, item] of Object.entries(aiDiagnoses)) {
            if (item?.answer) {
                lines.push(`### ${escape(key)} (${escape(item.model || 'AI provider')})`, '', escape(item.answer), '');
            }
        }
    }
    lines.push('## Saved configurations and resources', '', 'Configuration values express recorded intent. Resource snapshots below were persisted at case completion; they are not stage telemetry. Live deployment snapshots are excluded.', '');
    const seen = new Set();
    for (const run of runs) {
        if (seen.has(run.caseId)) continue;
        seen.add(run.caseId);
        lines.push(`### Case ${escape(run.caseId)}`, '', 'Saved configuration and benchmark inputs:', '', jsonBlock(run.configuration), '', `Resource source: ${escape(run.resourcesScope)}`, '');
        if (run.resources) lines.push(jsonBlock(run.resources), '');
        else lines.push(escape(run.resourcesReason), '');
    }
    lines.push('## Recorded artifact references', '', 'Paths and identifiers below are retained references; availability of the referenced files has not been checked.', '');
    const references = artifactReferences(workflow, 'workflow.');
    artifactReferences(details?.evaluation, 'evaluation.', references);
    for (const [index, entry] of entries.entries()) {
        artifactReferences(entry.case || entry, `cases.${index}.case.`, references);
        artifactReferences(entry.evaluation, `cases.${index}.evaluation.`, references);
    }
    if (!references.length) lines.push('No artifact references were saved.', '');
    else for (const [path, value] of references) lines.push(`### ${escape(path)}`, '', typeof value === 'object' && value !== null ? jsonBlock(value) : escape(value), '');
    return `${lines.join('\n').trim()}\n`;
}

const htmlEscape = (value) => String(value ?? 'Not recorded')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');

/** Build a self-contained HTML benchmark report with operating-point conclusions and full stage tables. */
export function buildHtmlResultReport(details, guideType) {
    const workflow = details?.workflow || {};
    const runs = buildExplorerRuns(details);
    const title = htmlEscape(workflow.name || 'Benchmark Evidence Report');
    const caseIds = [...new Set(runs.map((r) => r.caseId))];
    const caseCards = caseIds.map((caseId) => {
        const caseRuns = runs.filter((r) => r.caseId === caseId);
        const head = caseRuns[0];
        const ops = head?.operatingPoints;
        const opsHtml = ops
            ? `<div class="ops">
                <div><span>Recommended load</span><strong>${ops.recommended_load != null ? `${htmlEscape(ops.recommended_load)} ${htmlEscape(ops.unit)}` : 'No stage met SLO'}</strong></div>
                <div><span>SLO boundary</span><strong>${ops.slo_configured ? (ops.slo_boundary_located ? 'Located (Edge)' : 'Lower bound (Floor)') : 'Measure only'}</strong></div>
                <div><span>First failing load</span><strong>${ops.first_breach_load != null ? `${htmlEscape(ops.first_breach_load)} ${htmlEscape(ops.unit)}` : '—'}</strong></div>
                <div><span>Throughput peak</span><strong>${ops.peak_total_tps != null ? `${htmlEscape(ops.peak_total_tps)} tok/s @ ${htmlEscape(ops.peak_load)} ${htmlEscape(ops.unit)}` : '—'}</strong></div>
              </div>`
            : '';
        const rowsHtml = caseRuns.map((run) => {
            const cells = ['throughput', 'totalThroughput', 'ttft', 'tpot', 'itl', 'itlChunk', 'e2e', 'successRate'].map((key) => {
                const m = readResultMetric(run, key, 'p95');
                return `<td>${htmlEscape(valueText(m))}</td>`;
            }).join('');
            return `<tr><td>${htmlEscape(run.scopeLabel)}</td><td>${htmlEscape(run.load != null ? `${run.load} ${run.loadKind === 'rate' ? 'req/s' : 'conc.'}` : 'Full')}</td><td>${htmlEscape(`${run.isl ?? '—'} / ${run.osl ?? '—'}`)}</td>${cells}</tr>`;
        }).join('');
        const cf = head?.caseForensics?.schema_version === 1 ? head.caseForensics : null;
        const forensicsHtml = cf?.verdict?.headline
            ? `<div class="ops">
                <div><span>Primary bottleneck</span><strong>${htmlEscape(cf.verdict.bottleneck)} (${htmlEscape(cf.verdict.severity)})</strong></div>
                <div><span>Forensics headline</span><strong>${htmlEscape(cf.verdict.headline)}</strong></div>
                ${(cf.findings || []).slice(0, 3).map((f) => `<div><span>${htmlEscape(f.title)}</span><strong>${htmlEscape(f.root_cause || f.summary)}</strong></div>`).join('')}
              </div>`
            : '';
        return `<section class="card">
            <h2>${htmlEscape(head?.label || caseId)} <small>(${htmlEscape(head?.guide || guideType || 'configuration')})</small></h2>
            ${opsHtml}
            ${forensicsHtml}
            <div class="table-wrap"><table>
                <thead><tr><th>Scope</th><th>Load</th><th>ISL / OSL</th><th>Output TPS</th><th>Total TPS</th><th>TTFT P95</th><th>TPOT P95</th><th>ITL P95</th><th>Chunk ITL P95</th><th>E2E P95</th><th>Success</th></tr></thead>
                <tbody>${rowsHtml}</tbody>
            </table></div>
        </section>`;
    }).join('\n');

    return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>${title}</title>
<style>
  body { font-family: system-ui, -apple-system, sans-serif; background: #0b1120; color: #e2e8f0; margin: 0; padding: 32px; line-height: 1.5; }
  header { border-bottom: 1px solid #1e293b; padding-bottom: 16px; margin-bottom: 24px; }
  h1 { margin: 0 0 8px; font-size: 22px; color: #f8fafc; }
  .meta { font-size: 12px; color: #94a3b8; }
  .card { background: #111827; border: 1px solid #1f2937; border-radius: 12px; padding: 20px; margin-bottom: 20px; }
  .card h2 { margin: 0 0 14px; font-size: 16px; color: #38bdf8; }
  .card h2 small { color: #94a3b8; font-weight: normal; font-size: 12px; }
  .ops { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; background: #0f172a; border: 1px solid #1e293b; border-radius: 8px; padding: 12px; margin-bottom: 16px; }
  .ops span { display: block; font-size: 11px; color: #94a3b8; }
  .ops strong { font-size: 15px; color: #34d399; }
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th, td { border-bottom: 1px solid #1f2937; padding: 8px 10px; text-align: left; font-variant-numeric: tabular-nums; }
  th { color: #94a3b8; font-weight: 600; background: #0f172a; }
</style>
</head>
<body>
  <header>
    <h1>${title}</h1>
    <div class="meta">Evaluation ID: ${htmlEscape(workflow.id || details?.evaluation?.id)} · Status: ${htmlEscape(workflow.status || details?.evaluation?.status)} · Created: ${htmlEscape(workflow.created_at)} · Finished: ${htmlEscape(workflow.finished_at)}</div>
  </header>
  ${caseCards || '<p>No saved benchmark results are available.</p>'}
</body>
</html>\n`;
}
