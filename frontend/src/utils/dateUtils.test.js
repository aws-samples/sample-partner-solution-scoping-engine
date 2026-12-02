import { describe, expect, it } from 'vitest';
import { formatDate } from './dateUtils';

describe('formatDate', () => {
  it('formats a date in US English with a 12-hour clock', () => {
    // No time zone suffix, so the date is read and printed in local time on any machine.
    expect(formatDate('2025-05-19T15:30:00')).toBe('May 19, 2025, 3:30 PM');
  });

  it.each([undefined, null, '', 'not a date'])('returns an empty string for %s', (value) => {
    expect(formatDate(value)).toBe('');
  });
});
