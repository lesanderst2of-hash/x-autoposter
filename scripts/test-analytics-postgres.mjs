/* Run against a temporary PGlite PostgreSQL engine; no production URL accepted. */
import {readFile} from 'node:fs/promises';
import {pathToFileURL} from 'node:url';
import assert from 'node:assert/strict';
if(process.argv.length!==3)throw Error('provide_local_pglite_module_path');
const {PGlite}=await import(pathToFileURL(process.argv[2]).href),db=new PGlite();
let checks=0;
const check=(actual,expected)=>{assert.deepEqual(actual,expected);checks++;};
try{
  await db.exec('CREATE ROLE anon NOLOGIN; CREATE ROLE authenticated NOLOGIN; CREATE SCHEMA xautoposter; CREATE TABLE xautoposter.production_sentinel(value text); INSERT INTO xautoposter.production_sentinel VALUES (\'unchanged\');');
  const {readdir}=await import('node:fs/promises'),dir=new URL('../supabase/migrations/',import.meta.url),file=(await readdir(dir)).find(f=>f.endsWith('_account_feedback_private.sql'));
  await db.exec(await readFile(new URL(file,dir),'utf8'));
  check((await db.query("SELECT tablename,rowsecurity FROM pg_tables WHERE schemaname='xanalytics' ORDER BY tablename")).rows.length,10);
  check((await db.query("SELECT bool_and(rowsecurity) AS guarded FROM pg_tables WHERE schemaname='xanalytics'")).rows[0].guarded,true);
  check((await db.query("SELECT bool_and(relforcerowsecurity) AS forced FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='xanalytics' AND c.relkind='r'")).rows[0].forced,true);
  for(const role of ['anon','authenticated'])for(const table of ['analytics_posts','analytics_snapshots','analytics_operations','analytics_reports']){
    check((await db.query(`SELECT has_table_privilege('${role}','xanalytics.${table}','SELECT,INSERT,UPDATE,DELETE') AS access`)).rows[0].access,false);
  }
  check((await db.query("SELECT value FROM xautoposter.production_sentinel")).rows[0].value,'unchanged');
  await db.exec('CREATE ROLE feedback_worker NOLOGIN; GRANT xanalytics_write TO feedback_worker; CREATE ROLE feedback_console NOLOGIN; GRANT xanalytics_read TO feedback_console;');
  await db.exec('SET ROLE feedback_worker');
  await db.query("INSERT INTO xanalytics.analytics_posts VALUES('p','123',NULL,'456','2026-10-16T00:00:00.000000+00:00','fixture','hash','other','fixture','[]','unknown','fixture',NULL,'owner_csv','2026-10-18T00:00:00.000000+00:00')");
  check((await db.query('SELECT COUNT(*)::integer AS n FROM xanalytics.analytics_posts')).rows[0].n,1);
  await db.exec("UPDATE xanalytics.analytics_posts SET x_id='457',identity_basis='owner_csv' WHERE id='p'");checks++;
  for(const statement of ["DELETE FROM xanalytics.analytics_posts WHERE id='p'","UPDATE xanalytics.analytics_posts SET text='altered' WHERE id='p'","CREATE TABLE xanalytics.forbidden(id int)"]){await assert.rejects(db.exec(statement));checks++;}
  await db.exec("INSERT INTO xanalytics.analytics_post_labels VALUES('label','p','2026-10-18T00:00:00.000000+00:00','tool_share','fixture','owner-v1')");checks++;
  await assert.rejects(db.exec("UPDATE xanalytics.analytics_post_labels SET topic='changed' WHERE id='label'"));checks++;
  await assert.rejects(db.exec("DELETE FROM xanalytics.analytics_post_labels WHERE id='label'"));checks++;
  await db.exec('RESET ROLE; SET ROLE feedback_console');
  check((await db.query('SELECT x_id FROM xanalytics.analytics_posts')).rows[0].x_id,'457');
  await assert.rejects(db.exec("INSERT INTO xanalytics.analytics_posts SELECT * FROM xanalytics.analytics_posts"));checks++;
  await db.exec('RESET ROLE');
  await db.exec(await readFile(new URL('../sql/analytics-rollback.sql',import.meta.url),'utf8'));
  await db.exec('SET ROLE feedback_worker');await assert.rejects(db.query('SELECT * FROM xanalytics.analytics_posts'));checks++;
  await db.exec('RESET ROLE');check((await db.query('SELECT COUNT(*)::integer AS n FROM xanalytics.analytics_posts')).rows[0].n,1);
  check((await db.query('SELECT value FROM xautoposter.production_sentinel')).rows[0].value,'unchanged');
  const guarded=new PGlite();
  try{await guarded.exec('CREATE ROLE anon NOLOGIN; CREATE ROLE authenticated NOLOGIN; CREATE ROLE xanalytics_read LOGIN;');await assert.rejects(guarded.exec(await readFile(new URL(file,dir),'utf8')));checks++;await guarded.exec('ROLLBACK');check((await guarded.query("SELECT COUNT(*)::integer AS n FROM pg_tables WHERE schemaname='xanalytics'")).rows[0].n,0);}finally{await guarded.close();}
  console.log(JSON.stringify({engine:'PGlite PostgreSQL',checks,production_connections:0,migration:'passed',least_privilege:'passed',rollback_preserves_data:'passed'}));
}finally{await db.close();}
