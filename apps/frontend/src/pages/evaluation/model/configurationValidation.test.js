import assert from 'node:assert/strict';
import test from 'node:test';
import { validateConfigurationInputs } from './configurationValidation.js';

const base = { guide: 'optimized-baseline', modelServer: 'vllm', guideVariant: '', guideVariants: [], guideSettings: {}, customRows: [], replicaVariants: '1', tensorParallelVariants: '1', prefillReplicaVariants: '1', prefillTensorParallelVariants: '1', pdTopologyVariants: '', runtime: {} };
const validate = (patch) => validateConfigurationInputs({ ...base, ...patch });

test('empty runtime images are rejected before configuration generation', () => {
    for (const image of ['', '   ']) {
        assert.deepEqual(validate({ runtime: { image } }), [{
            field: 'image',
            message: 'Select a runtime image before generating a configuration.',
        }]);
    }
    assert.deepEqual(validate({ runtime: { image: 'registry.example/model-server:custom' } }), []);
});

test('empty custom name produces one field error; an empty argument value is legal', () => {
    const errors = validate({ customRows: [{ target: 'both', kind: 'argument', name: '', value: '' }] });
    assert.equal(errors.length, 1);
    assert.equal(errors[0].field, 'custom.0.name');
    assert.deepEqual(validate({ customRows: [{ target: 'both', kind: 'argument', name: 'enable-prefix-caching', value: '' }] }), []);
});
test('overlap marks both conflicting rows but allows separate P/D roles', () => {
    const rows = [{ target: 'both', kind: 'argument', name: 'max-model-len', value: '100' }, { target: 'decode', kind: 'argument', name: 'max-model-len', value: '200' }];
    assert.deepEqual(validate({ guide: 'pd-disaggregation', guideVariant: 'vllm', customRows: rows }).map(e => e.field).sort(), ['custom.0.name', 'custom.1.name']);
    rows[0].target = 'prefill';
    assert.deepEqual(validate({ guide: 'pd-disaggregation', guideVariant: 'vllm', customRows: rows }), []);
});
test('shared runtime conflict identifies the shared control and custom row', () => {
    const errors = validate({ runtime: { maxModelLen: '100' }, customRows: [{ target: 'both', kind: 'argument', name: 'max-model-len', value: '200' }] });
    assert.deepEqual(errors.map(e => e.field).sort(), ['custom.0.name', 'maxModelLen']);
});
test('invalid YAML and guide-specific values target their own fields', () => {
    const errors = validate({ guideSettings: { routerValues: 'router: [', cacheCpuGiB: '4', rdmaNicCount: '0' } });
    assert.deepEqual(errors.map(e => e.field).sort(), ['cacheCpuGiB', 'rdmaNicCount', 'routerValues']);
    assert.equal(validate({ guideSettings: { routerValues: '[]' } })[0].field, 'routerValues');
});
test('topology syntax errors identify topology controls', () => {
    assert.equal(validate({ tensorParallelVariants: '1,' })[0].field, 'tensorParallelVariants');
    assert.equal(validate({ guide: 'pd-disaggregation', guideVariant: 'vllm', pdTopologyVariants: '1:' })[0].field, 'pdTopologyVariants');
});
test('runtime bounds and unsupported prefill are field errors', () => {
    const errors = validate({ runtime: { maxNumSeqs: '0', gpuMemoryUtilization: '1.2' }, customRows: [{ target: 'prefill', kind: 'environment', name: 'BAD-NAME', value: '' }] });
    assert.deepEqual(errors.map(e => e.field).sort(), ['custom.0.name', 'custom.0.target', 'gpuMemoryUtilization', 'maxNumSeqs']);
});

test('administrator-managed Hugging Face environment variables are rejected', () => {
    for (const name of ['HF_HOME', 'HF_TOKEN', 'TRANSFORMERS_OFFLINE', 'HUGGINGFACE_HUB_CACHE']) {
        const errors = validate({ customRows: [{ target: 'both', kind: 'environment', name, value: 'x' }] });
        assert.equal(errors.length, 1, name);
        assert.equal(errors[0].field, 'custom.0.name');
        assert.match(errors[0].message, /managed by the platform administrator/);
    }
    assert.deepEqual(validate({ customRows: [{ target: 'both', kind: 'environment', name: 'VLLM_LOGGING_LEVEL', value: 'DEBUG' }] }), []);
});

test('server parameter errors map to active fields; network errors stay global', async () => {
    const { configurationServerErrors } = await import('./configurationValidation.js');
    const mapped = configurationServerErrors(['Precise token-load routing currently requires one EPP replica.', 'Requested topology needs 32 accelerators, but only 8 are available to Prism.', 'Connection refused'], { sweepEnabled: true, pdTopologyVariants: '1:2' });
    assert.deepEqual(mapped.map(error => error.field), ['routerValues', 'pdTopologyVariants']);
});

for (const availableAccelerators of [0, 1, 8]) {
    test(`GPU shortage (${availableAccelerators} available) does not block YAML input validation`, () => {
        assert.deepEqual(validate({ replicaVariants: '3', tensorParallelVariants: '4', availableAccelerators }), []);
        assert.deepEqual(validate({ guide: 'pd-disaggregation', guideVariant: 'vllm', pdTopologyVariants: '1:2', tensorParallelVariants: '4', prefillTensorParallelVariants: '4', availableAccelerators }), []);
    });
}


test('PD row validation identifies each invalid cell and ignores obsolete sweep inputs', () => {
    const row = { prefillReplicaCount: '2', prefillTpCount: '1', replicaCount: '2', tpCount: '4' };
    const inputs = { guide: 'pd-disaggregation', topologies: [row], pdTopologyVariants: 'invalid', replicaVariants: '', tensorParallelVariants: '' };
    assert.deepEqual(validate(inputs), []);
    assert.deepEqual(validate({ ...inputs, topologies: [row, { ...row, replicaCount: '', prefillTpCount: '0' }] }).map(error => error.field).sort(), ['topologies.1.prefillTpCount', 'topologies.1.replicaCount']);
    assert.equal(validate({ ...inputs, topologies: [] })[0].field, 'topologies');
});

test('PD server topology errors target the table while routing errors retain their own field', async () => {
    const { configurationServerErrors } = await import('./configurationValidation.js');
    const errors = configurationServerErrors([
        'Prefill TP must divide the attention heads.',
        'Requested topology needs 32 accelerators, but only 8 are available.',
        'Precise token-load routing currently requires one EPP replica.',
        'Connection refused',
    ], { topologyRows: true });
    assert.deepEqual(errors.map(error => error.field), ['topologies', 'topologies', 'routerValues']);
});


test('sweep range and filter errors map to the editable source fields', async () => {
    const { topologySweepFromConfiguration } = await import('./configuration.js');
    const sweep = topologySweepFromConfiguration();
    assert.deepEqual(validate({ guide: 'pd-disaggregation', sweep }), []);
    const invalid = validate({ guide: 'pd-disaggregation', sweep: { ...sweep, prefillReplicaVariants: '1-', maxAccelerators: '-2' } });
    assert.deepEqual(invalid.map(error => error.field), ['sweep.prefillReplicaVariants', 'sweep.maxAccelerators']);
    assert.equal(validate({ guide: 'pd-disaggregation', sweep: { ...sweep, fixedAccelerators: '1' } })[0].field, 'topologies');
});

test('Wide-EP defers sizing to the Guide and saves the planned roles instead of sweep defaults', async () => {
    const { configurationTopologyRequest, plannedConfigurationTopology } = await import('./configuration.js');
    const placeholder = { replicaCount: 1, tpCount: 1, prefillReplicaCount: 0, prefillTpCount: 0, gpuCount: 0 };
    assert.deepEqual(configurationTopologyRequest('wide-ep', 1, 1, 0, 0), {});
    const inputs = { wideEpObjective: 'min-accelerators', decodeWideEpRanksPerPod: '2', decodeWideEpReplicas: '', prefillDataParallelSize: '4' };
    const decodeOnly = { wideEpObjective: 'min-accelerators', decodeWideEpRanksPerPod: 2 };
    assert.deepEqual(configurationTopologyRequest('wide-ep', 1, 1, 0, 0, inputs), decodeOnly);
    assert.deepEqual(configurationTopologyRequest('wide-ep', 1, 1, 0, 0, inputs, true), { ...decodeOnly, prefillDataParallelSize: 4 });
    assert.deepEqual(validate({ guide: 'wide-ep', guideSettings: { rdmaNicCount: '2' } }), []);
    assert.deepEqual(validate({ guide: 'wide-ep', guideSettings: { rdmaNicMtu: '9000' } }), []);
    assert.equal(validate({ guide: 'wide-ep', guideSettings: { rdmaNicMtu: '1.5' } })[0].field, 'rdmaNicMtu');
    assert.equal(validate({ guide: 'wide-ep', guideSettings: { rdmaNicCount: '0' } })[0].field, 'rdmaNicCount');
    assert.deepEqual(plannedConfigurationTopology('wide-ep', placeholder, {
        plannedReplicasByRole: { decode: 1 },
        tensorParallelSizeByRole: { decode: 8 },
        dataParallelSizeByRole: { decode: 2 },
        requestedAccelerators: 16,
    }), { replicaCount: 1, tpCount: 8, prefillReplicaCount: 0, prefillTpCount: 0, gpuCount: 16 });
    assert.deepEqual(plannedConfigurationTopology('wide-ep', placeholder, {
        plannedReplicasByRole: { prefill: 1, decode: 2 },
        tensorParallelSizeByRole: { prefill: 2, decode: 4 },
        requestedAccelerators: 10,
    }), { replicaCount: 2, tpCount: 4, prefillReplicaCount: 1, prefillTpCount: 2, gpuCount: 10 });
    assert.throws(() => plannedConfigurationTopology('wide-ep', placeholder, {}), /missing role/);
    assert.deepEqual(configurationTopologyRequest('pd-disaggregation', 2, 4, 1, 2), {
        replicas: 2, tensorParallelSize: 4, prefillReplicas: 1, prefillTensorParallelSize: 2,
        decodeReplicas: 2, decodeTensorParallelSize: 4,
    });
});

test('wide-ep skips free-form replica/TP validation and allows prefill overrides when dual roles exist', async () => {
    const { expandConfigurationTopologies } = await import('./configuration.js');
    assert.deepEqual(validate({ guide: 'wide-ep', replicaVariants: '', tensorParallelVariants: '' }), []);
    assert.deepEqual(expandConfigurationTopologies({ guide: 'wide-ep', replicaVariants: '', tensorParallelVariants: '' }), [
        { prefillReplicaCount: 0, replicaCount: 1, prefillTpCount: 0, tpCount: 1, gpuCount: 0 },
    ]);
    const prefillRow = [{ target: 'prefill', kind: 'environment', name: 'VLLM_LOGGING_LEVEL', value: 'DEBUG' }];
    assert.equal(validate({ guide: 'wide-ep', supportsDualRoles: false, customRows: prefillRow })[0].field, 'custom.0.target');
    assert.deepEqual(validate({ guide: 'wide-ep', supportsDualRoles: true, customRows: prefillRow }), []);
});
