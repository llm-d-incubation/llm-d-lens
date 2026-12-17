import assert from 'node:assert/strict';
import test from 'node:test';
import { planningTimeline } from './planningSteps.js';

test('joint-search progress is shown once and updates with the final message', () => {
    const finalMessage = 'Joint search compared G2 CPU KV offload (host memory) and Dynamo KV Router options from the start. '
        + '2 simulated topology candidate(s) passed initial cluster validation.';
    const timeline = planningTimeline([
        { phase: 'facts', status: 'complete', at: 1000 },
        {
            phase: 'generation',
            status: 'running',
            progress_key: 'manual_joint_search_generation',
            message: 'Searching with AISimulate Dynamo KV Router and CPU KV offload.',
            at: 2000,
        },
        {
            phase: 'generation',
            status: 'complete',
            progress_key: 'manual_joint_search_generation',
            message: finalMessage,
            at: 5000,
        },
        { phase: 'candidate_validation', status: 'complete', message: 'Candidate requirements checked.', at: 6000 },
    ], 7000);

    const generationStep = timeline.find(step => step.label === 'Generate candidate topologies');
    assert.equal(generationStep.events.length, 2);
    assert.deepEqual(generationStep.events[0], {
        phase: 'generation',
        status: 'complete',
        progress_key: 'manual_joint_search_generation',
        message: finalMessage,
        at: 2000,
    });
    assert.equal(generationStep.events[1].phase, 'candidate_validation');
    assert.equal(generationStep.seconds, 5);
});

test('distinct generation events without progress_key are preserved in order', () => {
    const timeline = planningTimeline([
        { phase: 'generation', status: 'complete', message: 'AI proposed 2 candidate(s).', at: 1000 },
        { phase: 'generation', status: 'complete', message: 'Observed 3 qualified historical candidate seed(s).', at: 2000 },
    ], 3000);
    const generationStep = timeline.find(step => step.label === 'Generate candidate topologies');
    assert.equal(generationStep.events.length, 2);
    assert.equal(generationStep.events[0].message, 'AI proposed 2 candidate(s).');
    assert.equal(generationStep.events[1].message, 'Observed 3 qualified historical candidate seed(s).');
});
