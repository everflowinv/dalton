'use strict'

// Loaded by the branded outage.html generated for Dalton client profile builds.
globalThis.daltonOutageCopy = function daltonOutageCopy(reason, params) {
  const brand = params.get('brand') || ''
  // The sign-in notice names no product, so the page's own copy stands.
  if (!brand || reason === 'captive-portal') return null
  const isFixed = params.get('fixed') === '1'
  const copy = {
    offline: {
      title: 'You are offline',
      lede: `This computer has no network connection. ${brand} will pick up again as soon as it is back.`,
    },
    unreachable: isFixed
      ? {
          title: `Cannot reach ${brand}`,
          lede: 'Your connection looks fine, so this is either on our side or something between us: a VPN, a proxy or a corporate firewall.',
        }
      : {
          title: 'Cannot reach your server',
          lede: 'Nothing answered at this address. Check your network connection and that the server address is right.',
        },
    'server-error': isFixed
      ? {
          title: `${brand} is having trouble`,
          lede: 'The server answered with an error. This is on our side and usually clears on its own.',
        }
      : {
          title: 'Your server returned an error',
          lede: 'The server answered with an error. Please try again later or contact your administrator.',
        },
  }
  return copy[reason] || copy.unreachable
}
