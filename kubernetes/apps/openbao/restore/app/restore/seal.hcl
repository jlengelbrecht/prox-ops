seal "pkcs11" {
  lib           = "yubihsm"
  slot          = "0"
  pin           = "file:///openbao/userconfig/openbao-hsm-pin/pin"
  key_label     = "openbao-seal"
  key_id        = "0x0211"
  mechanism     = "CKM_RSA_PKCS_OAEP"
  rsa_oaep_hash = "sha256"
}
