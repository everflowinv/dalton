'use strict'

// "Mark all read" in the Dock menu and the tray icon's menu. The menu bar page
// sends its label (`markAllRead` beside the attention it reports) while it
// applies, so a page that cannot do it shows no item, and does the marking,
// asked over the channel a notification's Mark as read uses.

/** The label the page sent, or null. */
function menuLabel(raw) {
  return typeof raw === 'string' && raw.trim() ? raw.trim().slice(0, 60) : null
}

/** The menu item, as a list to spread: empty without a label. */
function markAllReadItems(label, onClick) {
  return label ? [{ label, click: onClick }] : []
}

function requestMarkAllRead(win) {
  win?.webContents.send('shell:notification-action', { id: '', action: 'mark-all-read', path: '' })
}

module.exports = { menuLabel, markAllReadItems, requestMarkAllRead }
