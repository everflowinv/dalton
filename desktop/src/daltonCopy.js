'use strict'

// The shell's copy for a client profile build: the profile's name in place of
// LangAlpha, and words for people whose administrator runs the server.

const config = require('./config')

const OWN = require('./locales/dalton.json')

function branded(node) {
  if (typeof node === 'string') return node.replaceAll('LangAlpha', () => config.brandName)
  return Object.fromEntries(Object.entries(node).map(([key, value]) => [key, branded(value)]))
}

function profileCopy(copy) {
  if (!config.isProfile) return copy
  return Object.fromEntries(Object.entries(copy).map(([language, words]) => {
    const own = OWN[language]
    // A build fixed to one server reads as the hosted service does.
    const outage = config.fixedOrigin
      ? { 'own-unreachable': words.outage.unreachable, 'own-server-error': words.outage['server-error'] }
      : own.outage
    return [language, branded({
      ...words,
      setup: { ...words.setup, ...own.setup },
      address: { ...words.address, ...own.address },
      outage: { ...words.outage, ...outage },
    })]
  }))
}

module.exports = { profileCopy }
