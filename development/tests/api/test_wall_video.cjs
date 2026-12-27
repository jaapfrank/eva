/* Run the exact packaged player state machine without network or household data. */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

test('only the requested clip advancing in the official player confirms playback', () => {
  const html = fs.readFileSync(path.join(__dirname,
    '../../../deploy/unifi-display-apk/app/src/main/assets/video.html'), 'utf8');
  let events, muted = false, clip = 'abcdefghijk', time = 0, playerState = 1;
  const context = {window: {}, YT: {
    PlayerState: {PLAYING:1, PAUSED:2, ENDED:0, BUFFERING:3},
    Player: function (_, settings) {
      events = settings.events;
      this.mute = () => { muted = true; };
      this.playVideo = () => {};
      this.getVideoData = () => ({video_id:clip});
      this.getPlayerState = () => playerState;
      this.getCurrentTime = () => time;
    }
  }};
  const js = html.match(/<script>([\s\S]*?)<\/script>/)[1];
  vm.runInNewContext(js.replace('__CLIP__', clip).replace('__MUTED__', 'true'), context);
  context.onYouTubeIframeAPIReady();
  events.onReady({target:context.player});
  assert.equal(muted, true);
  assert.equal(context.evaPlayback(), 'loading');
  events.onAutoplayBlocked();
  assert.equal(context.evaPlayback(), 'blocked');
  events.onStateChange({data:1});
  assert.equal(context.evaPlayback(), 'loading');
  time += 0.4;
  assert.equal(context.evaPlayback(), 'playing');
  assert.equal(context.evaPlayback(), 'loading');
  clip = 'zyxwvutsrqp';
  time += 0.4;
  assert.equal(context.evaPlayback(), 'error-2');
  // A stale event must never pause or close the requested clip.
  for (const [state, expected] of [[2, 'paused'], [0, 'ended']]) {
    clip = 'zyxwvutsrqp';
    playerState = state;
    events.onStateChange({data:state});
    assert.equal(context.evaPlayback(), 'error-2', expected);
    clip = '';
    assert.equal(context.evaPlayback(), 'loading');
    clip = 'abcdefghijk';
    playerState = 1;
    assert.equal(context.evaPlayback(), 'loading');
    playerState = state;
    assert.equal(context.evaPlayback(), expected);
    if (state === 2) {
      playerState = 1;
      events.onStateChange({data:1});
      time += 5;
      assert.equal(context.evaPlayback(), 'loading');
      time += 0.4;
      assert.equal(context.evaPlayback(), 'playing');
    }
  }
  events.onError({data:101});
  assert.equal(context.evaPlayback(), 'error-101');
});
