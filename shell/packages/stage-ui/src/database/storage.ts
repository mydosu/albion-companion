import indexedDbDriver from 'unstorage/drivers/indexedb'
import memoryDriver from 'unstorage/drivers/memory'

import { createStorage } from 'unstorage'

export const storage = createStorage({
  driver: memoryDriver(),
})

storage.mount('local', indexedDbDriver({ base: 'airi-local' }))
// 正文以 WSL 的 state.db 为准，落盘那份损坏过，导致她 32 小时不说话。
storage.mount('local:chat:sessions', memoryDriver())
storage.mount('outbox', indexedDbDriver({ base: 'airi-sync-queue' }))
