import { describe, expect, it } from 'vitest';
import { CONFIDENCE_GUIDANCE, confidenceExplanation } from './confidence';

describe('visible confidence guidance', () => {
  it('explains qualitative confidence and separates it from outcome probability', () => {
    expect(CONFIDENCE_GUIDANCE).toContain('qualitative assessments');
    expect(CONFIDENCE_GUIDANCE).toContain('not measured calibration scores');
    expect(CONFIDENCE_GUIDANCE).toContain('distinct from the probability');
  });
});

describe('confidenceExplanation', () => {
  it.each(['high', 'medium', 'low'] as const)(
    'describes %s confidence without implying measured reliability',
    (confidence) => {
      const explanation = confidenceExplanation(confidence);
      expect(explanation).toContain(`The ${confidence} label is a qualitative assessment`);
      expect(explanation).toContain('not a measured calibration score');
      expect(explanation).toContain('or a guarantee of accuracy');
    },
  );
});
