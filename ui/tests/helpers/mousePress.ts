/**
 * A mouse press that ends, as every press in a browser does.
 *
 * A mousedown on its own leaves React DOM's onSelect plugin believing the mouse is
 * still down. This fires the mousedown, then the mouseup on the same element, and
 * returns the mousedown's dispatch result, so `expect(pressMouse(el)).toBe(false)`
 * still proves the mousedown was cancelled.
 */
import { fireEvent } from '@testing-library/react'

export function pressMouse(target: Document | Element | Window, init?: MouseEventInit): boolean {
  const notCancelled = fireEvent.mouseDown(target, init)
  fireEvent.mouseUp(target, init)
  return notCancelled
}
