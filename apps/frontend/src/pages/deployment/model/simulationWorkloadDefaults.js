// Match the native AISimulate recommendation and synthetic traffic defaults.
export const SIMULATION_WORKLOAD_DEFAULTS = {
    maxAccelerators: 32,
    inputTokens: '1,024',
    outputTokens: '128',
    sharedPrefixPercent: '0%',
};

export function acceleratorLimitPlaceholder(available) {
    const limit = SIMULATION_WORKLOAD_DEFAULTS.maxAccelerators;
    return available != null && available < limit
        ? `${available} (available capacity)`
        : `${limit} (simulation default)`;
}

const { inputTokens, outputTokens, sharedPrefixPercent } = SIMULATION_WORKLOAD_DEFAULTS;
export const SIMULATION_WORKLOAD_DEFAULTS_SUMMARY =
    `If blank, joint simulation starts with ${inputTokens} input / ${outputTokens} output tokens and ${sharedPrefixPercent} shared prefix`;

export const SIMULATION_WORKLOAD_DEFAULTS_HINT =
    'These synthetic defaults are not measured traffic. Set shorter token counts if the workload does not fit the context window. Enter 1–99 to simulate shared input prefix reuse.';
