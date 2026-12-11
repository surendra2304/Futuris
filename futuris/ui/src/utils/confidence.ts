import type { ConfidenceLevel } from '../api/types';

export const CONFIDENCE_GUIDANCE =
  'High, medium, and low confidence are qualitative assessments, not measured calibration scores or guarantees of accuracy. Confidence is distinct from the probability that an outcome will happen.';

export function confidenceExplanation(confidence: ConfidenceLevel): string {
  return `The ${confidence} label is a qualitative assessment for this forecast, not a measured calibration score or a guarantee of accuracy.`;
}
