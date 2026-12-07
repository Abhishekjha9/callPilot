import { ParticipantKind, Room, RoomEvent, Track } from "livekit-client";

const LIMIT = 32 * 1024 * 1024;

export function prepareRecording(room: Room, onStart: () => void, onError: () => void) {
  const mime = ["audio/webm;codecs=opus", "audio/mp4", "audio/ogg;codecs=opus"].find(
    type => typeof MediaRecorder !== "undefined" && MediaRecorder.isTypeSupported(type),
  );
  if (!mime) throw new Error("This browser does not support call recording.");
  const context = new AudioContext();
  void context.resume().catch(() => {});
  const destination = context.createMediaStreamDestination();
  const recorder = new MediaRecorder(destination.stream, { mimeType: mime, audioBitsPerSecond: 64000 });
  const chunks: Blob[] = [];
  const sources = new Map<string, { source: MediaStreamAudioSourceNode; gain: GainNode; media: MediaStreamTrack }>();
  let size = 0;
  let invalid = false;
  let start = 0;
  let both = false;

  function sync() {
    const tracks = new Map<string, { media: MediaStreamTrack; muted: boolean; local: boolean }>();
    const mic = room.localParticipant.getTrackPublication(Track.Source.Microphone);
    if (mic?.track) tracks.set(mic.trackSid, { media: mic.track.mediaStreamTrack, muted: mic.isMuted, local: true });
    for (const participant of room.remoteParticipants.values()) {
      if (participant.kind !== ParticipantKind.AGENT) continue;
      for (const publication of participant.audioTrackPublications.values()) {
        if (publication.track) tracks.set(publication.trackSid, {
          media: publication.track.mediaStreamTrack, muted: publication.isMuted, local: false,
        });
      }
    }
    for (const [sid, node] of sources) {
      if (tracks.get(sid)?.media === node.media) continue;
      node.source.disconnect();
      node.gain.disconnect();
      sources.delete(sid);
    }
    for (const [sid, track] of tracks) {
      let node = sources.get(sid);
      if (!node) {
        const source = context.createMediaStreamSource(new MediaStream([track.media]));
        const gain = context.createGain();
        source.connect(gain).connect(destination);
        node = { source, gain, media: track.media };
        sources.set(sid, node);
      }
      node.gain.gain.value = track.muted ? 0 : 0.68;
    }
    both ||= !!mic?.track && [...tracks.values()].some(track => !track.local);
    if (tracks.size && !start && recorder.state === "inactive") {
      recorder.start(1000);
      start = performance.now();
      onStart();
    }
  }

  const events = [
    RoomEvent.TrackSubscribed, RoomEvent.TrackUnsubscribed, RoomEvent.LocalTrackPublished,
    RoomEvent.LocalTrackUnpublished, RoomEvent.TrackMuted, RoomEvent.TrackUnmuted, RoomEvent.Reconnected,
  ] as const;

  let stop: Promise<{ blob: Blob; duration: number } | null> | undefined;
  function close() {
    for (const event of events) room.off(event, sync);
    for (const { gain } of sources.values()) gain.disconnect();
    destination.stream.getTracks().forEach(track => track.stop());
    void context.close().catch(() => {});
  }

  recorder.addEventListener("error", () => { invalid = true; onError(); });
  recorder.addEventListener("dataavailable", event => {
    size += event.data.size;
    if (size > LIMIT) {
      invalid = true;
      chunks.length = 0;
      if (recorder.state !== "inactive") recorder.stop();
      onError();
    } else if (!invalid && event.data.size) {
      chunks.push(event.data);
    }
  });

  return {
    attach() {
      events.forEach(event => room.on(event, sync));
      sync();
    },
    finish(keep: boolean) {
      if (stop) return stop;
      stop = new Promise(resolve => {
        const duration = Math.round((performance.now() - start) / 1000);
        if (!start || recorder.state === "inactive") {
          close();
          resolve(null);
          return;
        }
        recorder.addEventListener("stop", () => {
          close();
          resolve(keep && both && !invalid && chunks.length
            ? { blob: new Blob(chunks, { type: recorder.mimeType }), duration }
            : null);
        }, { once: true });
        recorder.stop();
        for (const { gain } of sources.values()) gain.disconnect();
      });
      return stop;
    },
  };
}
