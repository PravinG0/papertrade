import test from 'node:test';
import assert from 'node:assert/strict';
import { mountGoogleButton } from '../src/googleSignIn.js';

test('Google sign-in initializes once, routes credentials to the active modal and ignores closed modals', () => {
  let initCalls = 0, renderCalls = 0, config;
  const client = {
    initialize(options) { initCalls++; config = options; },
    renderButton(element, options) { renderCalls++; assert.equal(options.text, 'continue_with'); },
  };
  const element = { innerHTML: 'old' };
  const received = [];
  const close1 = mountGoogleButton(client, element, 'mock-client', value => received.push(['first', value]));
  config.callback('token-1');
  close1();
  config.callback('ignored');
  const close2 = mountGoogleButton(client, element, 'mock-client', value => received.push(['second', value]));
  close1();
  config.callback('token-2');
  close2();
  config.callback('ignored');
  assert.equal(initCalls, 1);
  assert.equal(renderCalls, 2);
  assert.equal(config.use_fedcm_for_button, true);
  assert.deepEqual(received, [['first', 'token-1'], ['second', 'token-2']]);
});

test('missing client or element does not initialize the Google library', () => {
  assert.equal(mountGoogleButton(null, {}, 'mock', () => {}), null);
  assert.equal(mountGoogleButton({}, null, 'mock', () => {}), null);
});
