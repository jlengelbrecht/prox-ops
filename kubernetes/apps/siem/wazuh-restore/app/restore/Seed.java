import com.password4j.BcryptFunction;
import java.nio.file.*;
class Seed {
 public static void main(String... args) throws Exception {
   String hash=BcryptFunction.getInstance(12).hash(Files.readString(Path.of("/run/admin/password"))).getResult();
   Files.writeString(Path.of("config/opensearch-security/internal_users.yml"),"_meta:\n  type: internalusers\n  config_version: 2\nadmin:\n  reserved: true\n  hash: '"+hash+"'\n  backend_roles: [admin]\n");
 }
}
