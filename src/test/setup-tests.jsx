// Shared setup for the Vitest suite.
//
// The app talks to the API exclusively through `fetch`, so tests stub it rather
// than standing up a server. `mockApi` maps a URL substring to the JSON payload
// (and optional status) that endpoint should answer with, which keeps individual
// tests focused on behaviour instead of request plumbing.

import '@testing-library/jest-dom/vitest'
import { afterEach, beforeEach, expect, vi } from 'vitest'
import { cleanup, configure } from '@testing-library/react'

// Every test file runs in its own happy-dom worker, so a full-suite run puts
// about a hundred React environments on one machine at once. A view that loads
// three mocked endpoints before it paints can then need longer than the
// library's 1s default to appear, which surfaced as a false "Unable to find
// element" failure. The longer wait weakens nothing: the element still has to
// arrive and the assertion is unchanged.
configure({ asyncUtilTimeout: 5000 })

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

// happy-dom's fetch is real, and it resolves a relative URL against its own
// default origin, so a test that never stubbed anything does not fail - it
// quietly attempts a connection to localhost:3000 and leaves "ECONNREFUSED" in
// the output for somebody to wonder about. This makes that a failure with the
// request in it instead.
//
// It stands aside for tests that already stubbed, which is why it asks whether
// fetch is a mock rather than replacing it outright: mockApi() is often called
// in a before() hook that has already run by the time this does.
beforeEach(() => {
  if (vi.isMockFunction(globalThis.fetch)) return
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input) => {
      const url = typeof input === 'string' ? input : input?.url
      throw new Error(
        `A test made a network request with nothing stubbed: ${url}. ` +
          'Call mockApi() with the routes this test needs.',
      )
    }),
  )
})

// Note for form tests: happy-dom does not implicitly submit a form when a submit
// button is clicked, so use `fireEvent.submit(form)` rather than clicking the
// button when the behaviour under test lives in an onSubmit handler.

/**
 * Stub `fetch` with a routing table.
 *
 * @param {Record<string, unknown | { body?: unknown, status?: number, contentType?: string }>} routes
 *   Keys are matched as substrings of the request URL, longest key first.
 * @returns {import('vitest').Mock} the mock, for asserting on calls.
 */
export const mockApi = vi.fn(function mockApi(routes) {
  // Every mutating call funnels through getCsrfToken(), which fetches this
  // endpoint when the cookie is absent. Stubbing it here keeps that plumbing out
  // of individual tests; a test may still override it by naming it explicitly.
  // My planner also loads the day-plan note; most tests do not care about it.
  const withDefaults = { '/api/auth/csrf/': { status: 'ok' }, '/personal/day-plan/': { note: null }, ...routes }
  const patterns = Object.keys(withDefaults).sort((a, b) => b.length - a.length)
  const fetchMock = vi.fn(async (input, init = {}) => {
    const url = typeof input === 'string' ? input : input.url
    const match = patterns.find(pattern => url.includes(pattern))
    if (match === undefined) throw new Error(`No stubbed route for ${init.method || 'GET'} ${url}`)
    const route = withDefaults[match]
    const isEnvelope = route && typeof route === 'object' && ('body' in route || 'status' in route || 'contentType' in route)
    const { body = {}, status = 200, contentType = 'application/json' } = isEnvelope ? route : { body: route }
    return {
      ok: status >= 200 && status < 300,
      status,
      headers: { get: name => (name.toLowerCase() === 'content-type' ? contentType : null) },
      json: async () => body,
      text: async () => (typeof body === 'string' ? body : JSON.stringify(body)),
    }
  })
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
})

/** Assert a request was made to a URL containing `fragment`, optionally with a method and expected body. */
export function expectRequest(fetchMock, fragment, method, expectedBody) {
  const call = fetchMock.mock.calls.find(([url, init = {}]) =>
    String(url).includes(fragment) && (!method || (init.method || 'GET') === method)
  )
  expect(call, `expected a ${method || 'GET'} request to ${fragment}`).toBeTruthy()
  if (expectedBody) {
    const body = JSON.parse(call[1]?.body || '{}')
    expect(body).toEqual(expectedBody)
  }
  return call
}
