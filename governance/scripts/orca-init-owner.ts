import { randomUUID } from "node:crypto";
import pg from "pg";
import { hashPassword } from "../packages/base/accounts/kdf.js";

async function main() {
  const connectionString = process.env.DATABASE_URL;
  const password = process.env.TIGERBOT_OWNER_PASSWORD ?? "";
  const email = process.env.TIGERBOT_OWNER_EMAIL?.trim().toLowerCase() ?? "";
  const name = process.env.TIGERBOT_WORKSPACE_NAME?.trim() ?? "";
  const slug = process.env.TIGERBOT_WORKSPACE_SLUG?.trim() ?? "";
  if (!connectionString || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/u.test(email) || email.length > 254
      || password.length < 12 || password.length > 128 || !name || name.length > 100
      || !/^[a-z0-9][a-z0-9-]{2,39}$/u.test(slug)) {
    throw new Error("请提供数据库连接、邮箱、12 至 128 字符的密码、工作区名称与标识");
  }
  const client = new pg.Client({ connectionString });
  await client.connect();
  try {
    await client.query("BEGIN");
    try {
      await client.query("SELECT pg_advisory_xact_lock(hashtext('tigerbot-orca-init-owner'))");
      const workspaces = await client.query<{ slug: string; email: string | null }>(
        `SELECT w.slug, a.email FROM workspaces w
         LEFT JOIN members m ON w.id=m.workspace_id AND m.role='owner' AND m.status='active'
         LEFT JOIN accounts a ON a.id=m.account_id AND a.status='active'`,
      );
      if (workspaces.rows.length) {
        if (workspaces.rows.length !== 1 || workspaces.rows[0]?.slug !== slug || workspaces.rows[0].email !== email) {
          throw new Error("数据库已有工作区。首次开通只适用于新的独立实例");
        }
      } else {
        const ids = [randomUUID(), randomUUID(), randomUUID(), randomUUID()];
        const [account, tenant, workspace, member] = ids;
        await client.query("INSERT INTO accounts (id,email,display_name,password_hash) VALUES ($1,$2,$3,$4)",
          [account, email, name, hashPassword(password)]);
        await client.query("INSERT INTO tenants (id,name) VALUES ($1,$2)", [tenant, name]);
        await client.query("INSERT INTO workspaces (id,tenant_id,name,slug,industry,is_example) VALUES ($1,$2,$3,$4,'trading',false)",
          [workspace, tenant, name, slug]);
        await client.query("INSERT INTO members (id,workspace_id,member_no,name,role,account_id,status) VALUES ($1,$2,'MEM-001',$3,'owner',$4,'active')",
          [member, workspace, name, account]);
      }
      await client.query("COMMIT");
    } catch (error) {
      await client.query("ROLLBACK");
      throw error;
    }
    console.log(`ORCA 工作区已就绪。登录标识 ${slug}`);
  } finally {
    await client.end();
  }
}

main().catch((error: unknown) => {
  console.error(error instanceof Error ? error.message : "首次开通失败");
  process.exitCode = 1;
});
