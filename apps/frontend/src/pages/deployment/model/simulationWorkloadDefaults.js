// Keep these display values in sync with the backend AISim joint-search defaults.
export const SIMULATION_WORKLOAD_DEFAULTS = {
    inputTokens: '4,000',
    outputTokens: '1,000',
    sharedPrefixPercent: '50%',
};

const { inputTokens, outputTokens, sharedPrefixPercent } = SIMULATION_WORKLOAD_DEFAULTS;
export const SIMULATION_WORKLOAD_DEFAULTS_SUMMARY =
    `If blank, joint simulation starts with ${inputTokens} input / ${outputTokens} output tokens and ${sharedPrefixPercent} shared prefix`;

export const SIMULATION_WORKLOAD_DEFAULTS_HINT =
    'These synthetic defaults are not measured traffic. Joint simulation may reduce default token counts to fit the context window or increase the default prefix share to fit one 16-token block. Enter 1–99 to override the shared-prefix percentage.';
