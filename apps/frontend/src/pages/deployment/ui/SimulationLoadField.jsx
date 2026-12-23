import { Input, ToggleGroup } from '../../../shared/ui';

const QPS_REQUIRED = 'Enter a QPS greater than 0. Decimals are allowed.';

export function simulationLoadError(loadTarget, requestRate) {
    const qps = Number(requestRate);
    return loadTarget === 'requestRate' && (!Number.isFinite(qps) || qps <= 0) ? QPS_REQUIRED : '';
}

export function handleSimulationLoadTargetChange(target, { setLoadTarget, setValues, setError }) {
    setError('');
    setLoadTarget(target);
    setValues(current => ({ ...current, concurrency: '', requestRate: '' }));
}

export default function SimulationLoadField({ loadTarget, value, onTargetChange, onChange }) {
    const qps = loadTarget === 'requestRate';
    return <div className="text-sm text-theme-text">
        <div className="flex flex-wrap items-center justify-between gap-2">
            <span>Load target</span>
            <ToggleGroup size="xs" value={loadTarget} options={[{ value: 'concurrency', label: 'Concurrency' }, { value: 'requestRate', label: 'QPS' }]} onChange={onTargetChange} />
        </div>
        <Input key={loadTarget} className="mt-1.5" type="number" aria-label={qps ? 'Request rate (QPS)' : 'Concurrent requests'}
            min={qps ? undefined : '1'} step={qps ? 'any' : '1'} required={qps} value={value ?? ''}
            placeholder={qps ? 'Required' : '10 (recommended default)'}
            onInvalid={qps ? event => event.currentTarget.setCustomValidity(QPS_REQUIRED) : undefined}
            onChange={event => {
                event.currentTarget.setCustomValidity(simulationLoadError(loadTarget, event.currentTarget.value));
                onChange(event);
            }} />
        <p className="mt-1 text-xs text-theme-muted">{qps ? QPS_REQUIRED : 'Joint simulation uses the AISimulate default of 10 when left blank.'}</p>
    </div>;
}
