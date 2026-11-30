'use strict'

/*
 * Tests for mergeTextParts, which merges adjacent text parts in an array
 * of assistant parts. This prevents long replies from exceeding the 200-part
 * cap when a provider chunks them into many small pieces.
 */

const test = require('node:test')
const assert = require('node:assert/strict')

const api = require('../../../../build/main/ipc.cjs')
const { mergeTextParts } = api

test('mergeTextParts returns empty array for empty input', () => {
  const result = mergeTextParts([])
  assert.deepEqual(result, [])
})

test('mergeTextParts returns single part unchanged', () => {
  const parts = [{ type: 'text', text: 'Hello' }]
  const result = mergeTextParts(parts)
  assert.deepEqual(result, parts)
})

test('mergeTextParts merges adjacent text parts', () => {
  const parts = [
    { type: 'text', text: 'Hello' },
    { type: 'text', text: ' world' },
  ]
  const result = mergeTextParts(parts)
  assert.deepEqual(result, [{ type: 'text', text: 'Hello world' }])
})

test('mergeTextParts merges multiple adjacent text parts', () => {
  const parts = [
    { type: 'text', text: 'Hello' },
    { type: 'text', text: ' world' },
    { type: 'text', text: '! How' },
    { type: 'text', text: ' are you?' },
  ]
  const result = mergeTextParts(parts)
  assert.deepEqual(result, [
    { type: 'text', text: 'Hello world! How are you?' },
  ])
})

test('mergeTextParts preserves non-text parts between text parts', () => {
  const parts = [
    { type: 'text', text: 'Hello' },
    { type: 'tool_use', name: 'calculator', args: { a: 2, b: 3 } },
    { type: 'text', text: ' world' },
  ]
  const result = mergeTextParts(parts)
  assert.deepEqual(result, [
    { type: 'text', text: 'Hello' },
    { type: 'tool_use', name: 'calculator', args: { a: 2, b: 3 } },
    { type: 'text', text: ' world' },
  ])
})

test('mergeTextParts handles mixed adjacent and separated text parts', () => {
  const parts = [
    { type: 'text', text: 'Hello' },
    { type: 'tool_use', name: 'calculator', args: { a: 2, b: 3 } },
    { type: 'text', text: ' world' },
    { type: 'text', text: '! How' },
  ]
  const result = mergeTextParts(parts)
  assert.deepEqual(result, [
    { type: 'text', text: 'Hello' },
    { type: 'tool_use', name: 'calculator', args: { a: 2, b: 3 } },
    { type: 'text', text: ' world! How' },
  ])
})

test('mergeTextParts preserves tool_result parts', () => {
  const parts = [
    { type: 'text', text: 'Hello' },
    { type: 'tool_result', name: 'calculator', content: [{ type: 'text', text: '5' }] },
    { type: 'text', text: ' world' },
  ]
  const result = mergeTextParts(parts)
  assert.deepEqual(result, [
    { type: 'text', text: 'Hello' },
    { type: 'tool_result', name: 'calculator', content: [{ type: 'text', text: '5' }] },
    { type: 'text', text: ' world' },
  ])
})

test('mergeTextParts handles only text parts', () => {
  const parts = [
    { type: 'text', text: 'Part 1' },
    { type: 'text', text: 'Part 2' },
    { type: 'text', text: 'Part 3' },
  ]
  const result = mergeTextParts(parts)
  assert.deepEqual(result, [{ type: 'text', text: 'Part 1Part 2Part 3' }])
})

test('mergeTextParts handles only non-text parts', () => {
  const parts = [
    { type: 'tool_use', name: 'calculator', args: { a: 2, b: 3 } },
    { type: 'tool_use', name: 'weather', args: { city: 'London' } },
  ]
  const result = mergeTextParts(parts)
  assert.deepEqual(result, parts)
})

test('mergeTextParts does not modify original array', () => {
  const parts = [
    { type: 'text', text: 'Hello' },
    { type: 'text', text: ' world' },
  ]
  const result = mergeTextParts(parts)
  assert.notEqual(result, parts)
})
