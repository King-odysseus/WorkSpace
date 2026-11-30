// Zuri's reply read as it is written: one JSON event to a line. "delta" events
// add to the text on screen, and a final "done" event carries the whole answer
// and anything proposed with it.

export const STREAM_CONTENT_TYPE = 'application/x-ndjson'

export const isReplyStream = response => Boolean(response.headers?.get?.('content-type')?.includes(STREAM_CONTENT_TYPE))

export async function readReplyStream(response, onText) {
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let text = ''
  for (;;) {
    const { value, done } = await reader.read()
    buffer += done ? decoder.decode() : decoder.decode(value, { stream: true })
    const lines = buffer.split('\n')
    buffer = done ? '' : lines.pop()
    for (const line of lines) {
      if (!line.trim()) continue
      const event = JSON.parse(line)
      if (event.type === 'delta') {
        text += event.text
        onText(text)
      } else if (event.type === 'done') return event
      else if (event.type === 'error') throw new Error(event.error || 'Zuri is unavailable.')
    }
    if (done) throw new Error('The connection dropped before Zuri finished. Send the message again.')
  }
}
