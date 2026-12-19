// Run in the indexer image with its own YAML and bcrypt libraries.
// All inputs and outputs stay in the init container's private filesystem.
import com.password4j.BcryptFunction;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.SecureRandom;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import org.yaml.snakeyaml.LoaderOptions;
import org.yaml.snakeyaml.Yaml;
import org.yaml.snakeyaml.constructor.SafeConstructor;

class SecuritySync {
    static final String ROLE = "wazuh-sso-operators";
    static final Yaml yaml = new Yaml(new SafeConstructor(new LoaderOptions()));

    static Map<String, Object> read(Path path) throws Exception {
        return yaml.load(Files.readString(path));
    }

    @SuppressWarnings("unchecked")
    static Map<String, Object> child(Map<String, Object> map, String key) {
        return (Map<String, Object>) map.get(key);
    }

    static void update(Path dir, String type, Map<String, Object> document) throws Exception {
        if (!type.equals(child(document, "_meta").get("type"))) {
            throw new IllegalStateException("Unexpected security document");
        }
        Files.writeString(dir.resolve(type + ".new.yml"), yaml.dump(document));
    }

    static boolean reader(Map<String, Object> users, Map<String, Object> definitions,
                          String name, String directory, String dls, List<String> fields) throws Exception {
        String secret = Files.readString(Path.of("/run", directory, "password"));
        if (!secret.matches("[A-Za-z0-9]{48}")) throw new IllegalArgumentException("Invalid reader key");
        var scope = Map.of("index_patterns", List.of("wazuh-alerts-4.x-*"),
                           "dls", dls, "fls", fields,
                           "allowed_actions", List.of("indices:data/read/search*"));
        definitions.put(name, Map.of("reserved", true, "index_permissions", List.of(scope)));
        var existing = child(users, name);
        String oldHash = existing == null ? null : (String) existing.get("hash");
        boolean rotate = oldHash == null || !BcryptFunction.getInstanceFromHash(oldHash).check(secret, oldHash);
        var user = Map.of("reserved", true, "opendistro_security_roles", List.of(name),
                          "hash", rotate ? BcryptFunction.getInstance(12).hash(secret).getResult() : oldHash);
        return !user.equals(users.put(name, user));
    }

    @SuppressWarnings("unchecked")
    public static void main(String[] args) throws Exception {
        if (args[0].equals("prepare")) {
            // Replace any temporary maintenance grant, including a block list.
            var settings = read(Path.of("/run/config/opensearch.yml"));
            settings.put("plugins.security.authcz.admin_dn", List.of("CN=wazuh-sync"));
            Files.writeString(Path.of("config/opensearch.yml"), yaml.dump(settings));
            return;
        }
        Path dir = Path.of(args[0]);
        String password = Files.readString(Path.of("/run/admin/password"));
        if (password.length() < 24 || password.length() > 72 ||
                !password.chars().allMatch(c -> c >= 33 && c <= 126)) {
            throw new IllegalArgumentException("Expected 24-72 printable ASCII characters without spaces");
        }
        var users = read(dir.resolve("internal_users.yml"));
        var admin = child(users, "admin");
        String hash = (String) admin.get("hash");
        // No cluster permissions, no writes, and no dashboard/manager login.
        var definitions = read(dir.resolve("roles.yml"));
        var previous = new java.util.HashMap<>(definitions);
        boolean changed = reader(users, definitions, "mcp_audit_counts", "counts",
                "{\"terms\":{\"rule.id\":[\"100101\",\"100102\"]}}", List.of("timestamp", "rule.id"));
        // The negative exists checks must be visible to DLS. Exclude documents
        // containing either raw field before allowing access to any fields.
        changed |= reader(users, definitions, "unifi_repeat_counts", "repeat", """
                {"bool":{"filter":[{"term":{"location":"10.20.66.1"}},
                  {"terms":{"rule.id":["100301","100317"]}}],
                  "must_not":[{"exists":{"field":"full_log"}},{"exists":{"field":"previous_output"}}]}}
                """, List.of("timestamp", "id", "rule.id", "location", "decoder.name",
                        "data.unifi.ips_list", "data.unifi.event_class", "full_log", "previous_output"));
        // All alert documents contribute to the total. Only these two fields are visible.
        changed |= reader(users, definitions, "daily_summary_counts", "daily",
                "{\"match_all\":{}}", List.of("timestamp", "rule.id"));
        if (!previous.equals(definitions)) update(dir, "roles", definitions);
        if (!BcryptFunction.getInstanceFromHash(hash).check(password, hash)) {
            admin.put("hash", BcryptFunction.getInstance(12).hash(password).getResult());
            changed = true;
        }
        if (changed) update(dir, "internalusers", users);

        var mappings = read(dir.resolve("roles_mapping.yml"));
        var roles = (List<String>) child(mappings, "all_access").get("backend_roles");
        if (!roles.contains(ROLE)) {
            roles.add(ROLE);
            update(dir, "rolesmapping", mappings);
        }

        var config = read(dir.resolve("config.yml"));
        var domains = child(child(child(config, "config"), "dynamic"), "authc");
        var basic = child(domains, "basic_internal_auth_domain");
        var authenticator = child(basic, "http_authenticator");
        var saml = read(Path.of("/run/config/saml.yml"));
        var current = child(domains, "saml_auth_domain");
        // Preserve the exchange key on restart. Only the security index retains it.
        String key = current == null ? HexFormat.of().formatHex(new SecureRandom().generateSeed(32))
                : (String) child(child(current, "http_authenticator"), "config").get("exchange_key");
        if (key == null || key.length() < 64) throw new IllegalStateException("Invalid exchange key");
        child(child(saml, "http_authenticator"), "config").put("exchange_key", key);
        if (!saml.equals(current) || !Integer.valueOf(0).equals(basic.get("order"))
                || !Boolean.FALSE.equals(authenticator.get("challenge"))) {
            basic.put("order", 0);
            authenticator.put("challenge", false);
            domains.put("saml_auth_domain", saml);
            update(dir, "config", config);
        }
    }
}
