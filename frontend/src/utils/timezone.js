/**
 * Dayjs timezone utility
 * Reads TZ from window.__TZ__ (injected at container startup via docker-entrypoint.sh)
 * Falls back to Asia/Shanghai if not set
 */
import dayjs from 'dayjs'
import utc from 'dayjs/plugin/utc'
import timezone from 'dayjs/plugin/timezone'

dayjs.extend(utc)
dayjs.extend(timezone)

// Get timezone from window.__TZ__ (injected by docker-entrypoint.sh) or fallback
export const getTimezone = () => {
  if (typeof window !== 'undefined' && window.__TZ__) {
    return window.__TZ__
  }
  return 'Asia/Shanghai' // fallback default
}

/**
 * Format a date with the container's timezone
 * @param {string|Date} date - The date to format
 * @param {string} formatStr - The format string (default: 'YYYY-MM-DD HH:mm:ss')
 * @returns {string} Formatted date string
 */
export function formatDate(date, formatStr = 'YYYY-MM-DD HH:mm:ss') {
  if (!date) return '-'
  return dayjs.tz(date, getTimezone()).format(formatStr)
}

/**
 * Format a date to date only (YYYY-MM-DD)
 * @param {string|Date} date
 * @returns {string}
 */
export function formatDateOnly(date) {
  if (!date) return '-'
  return dayjs.tz(date, getTimezone()).format('YYYY-MM-DD')
}

/**
 * Get current time in the container's timezone
 * @returns {dayjs.Dayjs}
 */
export function now() {
  return dayjs().tz(getTimezone())
}

/**
 * Get start of day in the container's timezone
 * @param {string|Date} date
 * @returns {dayjs.Dayjs}
 */
export function startOfDay(date) {
  return dayjs.tz(date, getTimezone()).startOf('day')
}

/**
 * Get end of day in the container's timezone
 * @param {string|Date} date
 * @returns {dayjs.Dayjs}
 */
export function endOfDay(date) {
  return dayjs.tz(date, getTimezone()).endOf('day')
}

/**
 * Normalize a date-picker range value to day boundaries ("前闭后闭" by day).
 *
 * A daterange picker returns `['2026-01-01 00:00:00', '2026-01-31 00:00:00']`
 * for Jan 1 – Jan 31. Comparing timestamps against that end value would drop
 * everything after midnight on Jan 31, so callers should use the exclusive
 * upper bound instead: `value < endExclusive`.
 *
 * @param {[string, string]} range
 * @returns {{ start: string|null, endExclusive: string|null }} formatted 'YYYY-MM-DD HH:mm:ss'
 */
export function dayRangeBounds(range) {
  if (!range || range.length !== 2) return { start: null, endExclusive: null }
  const [startRaw, endRaw] = range
  const start = startRaw ? dayjs(startRaw).startOf('day') : null
  const endExclusive = endRaw ? dayjs(endRaw).startOf('day').add(1, 'day') : null
  return {
    start: start ? start.format('YYYY-MM-DD HH:mm:ss') : null,
    endExclusive: endExclusive ? endExclusive.format('YYYY-MM-DD HH:mm:ss') : null,
  }
}

export default {
  formatDate,
  formatDateOnly,
  now,
  startOfDay,
  endOfDay,
  dayRangeBounds,
  dayjs,
  getTimezone
}