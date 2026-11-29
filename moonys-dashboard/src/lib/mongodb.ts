import { MongoClient } from "mongodb";

const state = globalThis as typeof globalThis & { moonysMongo?: Promise<MongoClient> };

export async function mongoClient(): Promise<MongoClient> {
  const uri = process.env.MONGO_URI;
  if (!uri) throw new Error("MONGO_URI chưa được cấu hình");
  if (!state.moonysMongo) {
    const client = new MongoClient(uri, { promoteLongs: false, maxPoolSize: 5, serverSelectionTimeoutMS: 5000 });
    state.moonysMongo = client.connect().catch(async (error: unknown) => {
      delete state.moonysMongo;
      await client.close();
      throw error;
    });
  }
  return state.moonysMongo;
}

export async function moonysDb() {
  return (await mongoClient()).db(process.env.MONGO_DB_NAME || "moonys");
}

export async function pingDatabase(): Promise<{ ok: true; latencyMs: number }> {
  const start = performance.now();
  await (await moonysDb()).command({ ping: 1 });
  return { ok: true, latencyMs: Math.round(performance.now() - start) };
}
