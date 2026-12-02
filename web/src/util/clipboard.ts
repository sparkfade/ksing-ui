export async function copyText(text: string): Promise<void> {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text)
      return
    } catch {
      // Clipboard API may be blocked by permissions; try the legacy selection path.
    }
  }

  const previousFocus = document.activeElement
  const field = document.createElement('textarea')
  // A nonempty selection is necessary for some legacy browsers to dispatch
  // the copy event, even when an empty block should clear the clipboard.
  field.value = text || ' '
  field.readOnly = true
  field.style.cssText = 'position:fixed;top:0;left:0;opacity:0'
  document.body.appendChild(field)
  field.addEventListener('copy', event => {
    if (!event.clipboardData) return
    event.clipboardData.setData('text/plain', text)
    event.preventDefault()
  }, { once: true })
  try {
    field.focus({ preventScroll: true })
    field.select()
    if (!document.execCommand('copy')) throw new Error('Clipboard unavailable')
  } finally {
    field.remove()
    if (previousFocus instanceof HTMLElement) previousFocus.focus({ preventScroll: true })
  }
}
