# The SPIRE server (Kubernetes auth role spire-server): get its own CA signed
# by the root in pki-spire, and nothing else. Only the parameters SPIRE sends
# are allowed. That matters: the mount caps ttl at 7 days, but not_after would
# get past the cap. Whoever holds this can still make a CA that every SPIRE
# workload trusts. The role's batch token can't be renewed, so SPIRE logs in
# again for each signing. Written by scripts/openbao-configure.sh.
path "pki-spire/root/sign-intermediate" {
  capabilities       = ["update"]
  allowed_parameters = {
    "common_name"  = []
    "organization" = []
    "country"      = []
    "uri_sans"     = []
    "csr"          = []
    "ttl"          = []
  }
}
