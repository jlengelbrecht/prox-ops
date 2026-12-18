# Single-member throwaway Raft cluster. No service registration or retry_join.
disable_mlock = true
api_addr = "http://127.0.0.1:8200"
cluster_addr = "https://127.0.0.1:8201"
listener "tcp" {
  address         = "127.0.0.1:8200"
  cluster_address = "127.0.0.1:8201"
  tls_disable     = true
}
storage "raft" {
  path    = "/work/data"
  node_id = "restore-drill"
}
