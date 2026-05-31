// Validate that the Curb live Open Payments creds authenticate against the
// Interledger test network. Proves wallet address + keyId + private key + the
// RFC 9421 HTTP-message-signature flow all work, BEFORE we build the full demo.
//
//   OP_WALLET_ADDRESS=... OP_KEY_ID=... OP_PRIVATE_KEY_PATH=... node validate-auth.mjs
//
// No funds move: it resolves the wallet and requests a NON-interactive
// incoming-payment grant (signed). Prints a single JSON line.
import { createAuthenticatedClient } from '@interledger/open-payments'

const WALLET = process.env.OP_WALLET_ADDRESS
const KEY_ID = process.env.OP_KEY_ID
const PRIVATE_KEY_PATH = process.env.OP_PRIVATE_KEY_PATH

function fail(stage, err) {
  console.error(JSON.stringify({ ok: false, stage, error: String((err && err.message) || err) }))
  if (err && err.stack) console.error(err.stack)
  process.exit(1)
}

if (!WALLET || !KEY_ID || !PRIVATE_KEY_PATH) {
  fail('env', 'Set OP_WALLET_ADDRESS, OP_KEY_ID, OP_PRIVATE_KEY_PATH')
}

let client
try {
  client = await createAuthenticatedClient({
    walletAddressUrl: WALLET,
    privateKey: PRIVATE_KEY_PATH,
    keyId: KEY_ID,
  })
} catch (e) { fail('createAuthenticatedClient', e) }

let wa
try {
  wa = await client.walletAddress.get({ url: WALLET })
} catch (e) { fail('walletAddress.get', e) }

// Signed, non-interactive request — incoming-payment grants need no consent.
// A 401/invalid-signature here means the key/keyId/signing is wrong.
let grant
try {
  grant = await client.grant.request(
    { url: wa.authServer },
    { access_token: { access: [{ type: 'incoming-payment', actions: ['create', 'read', 'list'] }] } }
  )
} catch (e) { fail('grant.request(incoming-payment)', e) }

const tokenPresent = !!(grant && grant.access_token && grant.access_token.value)
console.log(JSON.stringify({
  ok: true,
  wallet: WALLET,
  asset: { assetCode: wa.assetCode, assetScale: wa.assetScale },
  authServer: wa.authServer,
  resourceServer: wa.resourceServer,
  signedRequest: 'incoming-payment grant',
  tokenPresent,
}, null, 2))
