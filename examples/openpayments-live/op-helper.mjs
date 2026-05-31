// Curb live Open Payments helper — drives the Open Payments / GNAP wire protocol
// against the Interledger test network using the official @interledger/open-payments
// SDK. Curb (the Python side) decides ALLOW/DENY and owns the audit; this helper only
// does protocol I/O. Curb NEVER holds funds; the rail moves the money.
//
// Subcommands (config via env). Result is one JSON line on STDOUT; human/diagnostic
// text goes to STDERR.
//
//   quote    — resolve sender+receiver, create an incoming payment on the receiver,
//              create a fixed-send quote for OP_DEBIT_VALUE minor units. Print the
//              quote. NON-interactive, moves no money.
//
//   prepare  — same quote, PLUS request the INTERACTIVE outgoing-payment grant
//              (capped at the quoted debitAmount) and print the consent URL +
//              continuation token IMMEDIATELY, then exit (no polling). You approve
//              the consent URL in a browser at your leisure.
//
//   finish   — after approval: continue the grant (OP_CONTINUE_URI/OP_CONTINUE_TOKEN)
//              and create the REAL outgoing payment for OP_QUOTE_ID. Moves play money.
//
// Env: OP_WALLET_ADDRESS, OP_KEY_ID, OP_PRIVATE_KEY_PATH, OP_RECEIVER_WALLET_ADDRESS
//      quote/prepare:  OP_DEBIT_VALUE (minor units, default "100")
//      finish:         OP_QUOTE_ID, OP_CONTINUE_URI, OP_CONTINUE_TOKEN
import { createAuthenticatedClient } from '@interledger/open-payments'

const env = process.env
const SENDER = env.OP_WALLET_ADDRESS
const KEY_ID = env.OP_KEY_ID
const PRIVATE_KEY_PATH = env.OP_PRIVATE_KEY_PATH
const RECEIVER = env.OP_RECEIVER_WALLET_ADDRESS

const log = (...a) => process.stderr.write(a.join(' ') + '\n')
const out = (obj) => process.stdout.write(JSON.stringify(obj) + '\n')

function die(stage, err) {
  const detail = {
    ok: false,
    stage,
    error: String((err && err.message) || err),
    status: err && err.status,
    code: err && err.code,
    description: err && err.description,
    validationErrors: err && err.validationErrors,
  }
  process.stderr.write(JSON.stringify(detail) + '\n')
  if (err && err.stack) process.stderr.write(err.stack + '\n')
  process.exit(1)
}

function requireEnv(names) {
  for (const n of names) if (!env[n]) die('env', `missing ${n}`)
}

async function makeClient() {
  return createAuthenticatedClient({ walletAddressUrl: SENDER, privateKey: PRIVATE_KEY_PATH, keyId: KEY_ID })
}

async function nonInteractiveGrant(client, authServer, type, actions) {
  const grant = await client.grant.request({ url: authServer }, { access_token: { access: [{ type, actions }] } })
  if (!grant.access_token?.value) throw new Error(`no access token for ${type} grant (interaction unexpectedly required?)`)
  return grant.access_token.value
}

// Resolve wallets, open an incoming payment on the receiver, and create a fixed-send
// quote (debitAmount = what leaves the sender = the amount Curb governs).
async function buildQuote(client) {
  const debitValue = env.OP_DEBIT_VALUE || '100'
  const sender = await client.walletAddress.get({ url: SENDER })
  const receiver = await client.walletAddress.get({ url: RECEIVER })

  const ipToken = await nonInteractiveGrant(client, receiver.authServer, 'incoming-payment', ['create', 'read', 'list'])
  const incoming = await client.incomingPayment.create(
    { url: receiver.resourceServer, accessToken: ipToken },
    { walletAddress: receiver.id }
  )

  const quoteToken = await nonInteractiveGrant(client, sender.authServer, 'quote', ['create', 'read'])
  const quote = await client.quote.create(
    { url: sender.resourceServer, accessToken: quoteToken },
    {
      walletAddress: sender.id,
      receiver: incoming.id,
      method: 'ilp',
      debitAmount: { assetCode: sender.assetCode, assetScale: sender.assetScale, value: String(debitValue) },
    }
  )
  return {
    sender,
    quote: { id: quote.id, receiver: incoming.id, debitAmount: quote.debitAmount, receiveAmount: quote.receiveAmount },
  }
}

async function cmdQuote() {
  requireEnv(['OP_WALLET_ADDRESS', 'OP_KEY_ID', 'OP_PRIVATE_KEY_PATH', 'OP_RECEIVER_WALLET_ADDRESS'])
  const client = await makeClient()
  const { quote } = await buildQuote(client)
  out({ ok: true, quote })
}

async function cmdPrepare() {
  requireEnv(['OP_WALLET_ADDRESS', 'OP_KEY_ID', 'OP_PRIVATE_KEY_PATH', 'OP_RECEIVER_WALLET_ADDRESS'])
  const client = await makeClient()
  const { sender, quote } = await buildQuote(client)

  const access = {
    type: 'outgoing-payment',
    actions: ['create', 'read', 'list'],
    identifier: sender.id,
    limits: { debitAmount: quote.debitAmount },
  }
  const grant = await client.grant.request(
    { url: sender.authServer },
    { access_token: { access: [access] }, interact: { start: ['redirect'] } }
  )
  if (!grant.interact?.redirect || !grant.continue?.uri) die('prepare', 'expected an interactive grant with redirect + continue')

  log('CONSENT_URL ' + grant.interact.redirect)
  out({
    ok: true,
    quote,
    redirect: grant.interact.redirect,
    continueUri: grant.continue.uri,
    continueToken: grant.continue.access_token.value,
  })
}

async function cmdFinish() {
  requireEnv(['OP_WALLET_ADDRESS', 'OP_KEY_ID', 'OP_PRIVATE_KEY_PATH', 'OP_QUOTE_ID', 'OP_CONTINUE_URI', 'OP_CONTINUE_TOKEN'])
  const client = await makeClient()
  const sender = await client.walletAddress.get({ url: SENDER })

  // The user has approved; continue the grant. A few short retries cover propagation
  // delay; the AS may rotate the continue token between polls.
  let token = null
  let contUri = env.OP_CONTINUE_URI
  let contToken = env.OP_CONTINUE_TOKEN
  for (let i = 0; i < 6 && !token; i++) {
    if (i) await new Promise((r) => setTimeout(r, 3000))
    try {
      const cont = await client.grant.continue({ url: contUri, accessToken: contToken })
      if (cont?.access_token?.value) { token = cont.access_token.value; break }
      if (cont?.continue?.uri) { contUri = cont.continue.uri; contToken = cont.continue.access_token.value }
      log(`grant still pending (attempt ${i + 1})`)
    } catch (e) {
      log(`continue error (attempt ${i + 1}): ${(e && e.message) || e}`)
    }
  }
  if (!token) die('finish', 'grant not approved yet — open the consent URL, approve, then re-run finish')

  const op = await client.outgoingPayment.create(
    { url: sender.resourceServer, accessToken: token },
    { walletAddress: sender.id, quoteId: env.OP_QUOTE_ID }
  )
  out({
    ok: true,
    outgoingPayment: {
      id: op.id,
      debitAmount: op.debitAmount,
      sentAmount: op.sentAmount,
      receiveAmount: op.receiveAmount,
      failed: op.failed,
    },
  })
}

const cmd = process.argv[2]
try {
  if (cmd === 'quote') await cmdQuote()
  else if (cmd === 'prepare') await cmdPrepare()
  else if (cmd === 'finish') await cmdFinish()
  else die('main', `unknown command ${cmd || '(none)'}; use 'quote', 'prepare', or 'finish'`)
} catch (e) {
  die(cmd || 'main', e)
}
