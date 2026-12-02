import assert from 'node:assert/strict'
import test from 'node:test'

import { healthStatus, readinessStatus } from '../src/probeStatus.ts'

const settled = { isFetching: false, isUninitialized: false }
const health = { status: 'ok' }
const ready = { status: 'ready', checks: { postgresql: 'available' } }
const unavailable = {
  status: 503,
  data: { status: 'not_ready', checks: { postgresql: 'unavailable' } },
}

test('both checks report their successful response independently', () => {
  assert.equal(healthStatus({ ...settled, data: health }), 'success')
  assert.equal(readinessStatus({ ...settled, data: ready }), 'success')
})

test('initial reads and refreshes display checking even with a cached result', () => {
  for (const status of [healthStatus, readinessStatus]) {
    assert.equal(status({ ...settled, isUninitialized: true }), 'checking')
    assert.equal(status({ ...settled, isFetching: true, data: ready, error: unavailable }), 'checking')
  }
})

test('only the defined database 503 is reported as unavailable', () => {
  assert.equal(readinessStatus({ ...settled, data: ready, error: unavailable }), 'unavailable')
  assert.equal(readinessStatus({ ...settled, error: { status: 503, data: null } }), 'unknown')
  assert.equal(readinessStatus({ ...settled, error: { ...unavailable, status: 500 } }), 'unknown')
  assert.equal(healthStatus({ ...settled, error: unavailable }), 'unknown')
})

test('transport failures and unexpected bodies display unknown', () => {
  for (const error of ['FETCH_ERROR', 'TIMEOUT_ERROR', 'PARSING_ERROR']) {
    assert.equal(healthStatus({ ...settled, data: health, error: { status: error } }), 'unknown')
    assert.equal(readinessStatus({ ...settled, data: ready, error: { status: error } }), 'unknown')
  }
  assert.equal(healthStatus({ ...settled, data: ready }), 'unknown')
  assert.equal(readinessStatus({ ...settled, data: { status: 'ready', checks: null } }), 'unknown')
})
