export type PendingRecording = {
  callId: string;
  userId: string;
  organizationId: string;
  token: string;
  endpoint: string;
  blob: Blob;
  duration: number;
  created: number;
};

async function store<T>(mode: IDBTransactionMode, action: (bucket: IDBObjectStore) => IDBRequest<T>) {
  const db = await new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open("callpilot-recording-outbox", 1);
    request.onupgradeneeded = () => request.result.createObjectStore("recordings", { keyPath: "callId" });
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
  try {
    return await new Promise<T>((resolve, reject) => {
      const transaction = db.transaction("recordings", mode);
      const request = action(transaction.objectStore("recordings"));
      transaction.oncomplete = () => resolve(request.result);
      transaction.onabort = transaction.onerror = () => reject(transaction.error);
    });
  } finally {
    db.close();
  }
}

export const stageRecording = (audio: PendingRecording) => store("readwrite", bucket => bucket.put(audio));
export const pendingRecordings = () => store("readonly", bucket => bucket.getAll() as IDBRequest<PendingRecording[]>);

export async function sendRecording(audio: PendingRecording) {
  const headers = { Authorization: "Bearer " + audio.token };
  for (let attempt = 0; attempt < 2; attempt++) {
    const response = await fetch(audio.endpoint, {
      method: "PUT", body: audio.blob, signal: AbortSignal.timeout(30000),
      headers: { ...headers, "Content-Type": audio.blob.type, "X-Recording-Duration": String(audio.duration) },
    }).catch(() => undefined);
    if (response?.ok || (response && [403, 410].includes(response.status))) {
      await store("readwrite", bucket => bucket.delete(audio.callId)).catch(() => {});
      return response.ok;
    }
    if (response && response.status < 500) break;
  }
  await fetch(audio.endpoint + "/failed", { method: "POST", headers, signal: AbortSignal.timeout(5000) }).catch(() => {});
  return false;
}

export async function pruneRecording(audio: PendingRecording) {
  if (Date.now() - audio.created < 86400000) return false;
  await store("readwrite", bucket => bucket.delete(audio.callId));
  return true;
}
