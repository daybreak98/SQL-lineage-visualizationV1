# Spark 任务中的标准执行设置

DS 仍提交原样 SQL、真实方言、主表和 JSON 键清单，不用先删 SET。下列支持只限 Spark 入口中的准确拼写和明确字面量；参考的是公开 Apache 实现，不是对现场厂商构建的确认。

| 本次识别的设置 | 适用条件和为什么不等于多读一个 JSON 键 |
| --- | --- |
| `mapreduce.input.fileinputformat.split.maxsize`、`hive.exec.reducers.bytes.per.reducer` | 有效正整数。前者是 Hadoop FileInputFormat 的分片上限，后者是 Hive 用来估算 reducer 数量的输入量。只在使用相应读取或 Hive 执行路径时生效。见 [Hadoop FileInputFormat](https://hadoop.apache.org/docs/r3.3.6/api/org/apache/hadoop/mapreduce/lib/input/FileInputFormat.html#setMaxInputSplitSize-org.apache.hadoop.mapreduce.Job-long-) 和 [Hive reducer 配置](https://hive.apache.org/docs/latest/user/configuration-properties/#hiveexecreducersbytesperreducer)。 |
| `spark.sql.files.maxRecordsPerFile`、三个 `hive.merge.*files` | Spark 每个输出文件最多写多少行（取有效正整数）；Hive 的 `mapfiles`、`mapredfiles`、`sparkfiles` **仅识别为 `false` 时**关闭对应执行引擎的写后小文件合并。它们可能改变数据放在哪些文件里。见 [Spark 3.5.8 配置](https://spark.apache.org/docs/3.5.8/configuration.html) 和 [Hive 文件合并配置](https://hive.apache.org/docs/latest/user/configuration-properties/#hivemergesparkfiles)。 |
| `spark.sql.parquet.filterPushdown=true`、`spark.sql.parquet.enableVectorizedReader=true` | 只适用于对应的 Spark Parquet 读取路径，分别是把既有过滤下推和向量化解码；不是更换字段绑定规则。见 [Spark 3.5.8 Parquet 说明](https://spark.apache.org/docs/3.5.8/sql-data-sources-parquet.html#configuration)。 |
| `spark.network.timeout`、`spark.rpc.askTimeout` | 这个入口接受明确的正数时长（ms、s、m）；它们限定 Spark 网络或 RPC 等多久，不是新输入。见 [Spark 3.5.8 网络配置](https://spark.apache.org/docs/3.5.8/configuration.html#networking)。 |
| `hive.strict.checks.type.safety=false`、`hive.mapred.mode=nonstrict` | 标准 Hive 类型安全检查决定查询是否准许执行，不重新定义已获准查询的字段绑定。见 [Hive 3.1.3 StrictChecks](https://github.com/apache/hive/blob/rel/release-3.1.3/common/src/java/org/apache/hadoop/hive/conf/HiveConf.java#L5431-L5471)。 |

如果 SQL 使用文件名、文件偏移、物理分区号，或用 LIMIT、窗口和依赖执行次序的聚合等观察执行布局，仍不能拿这些设置证明键可剪。[Spark 内置函数](https://spark.apache.org/docs/3.5.8/api/sql/index.html#spark_partition_id) 和 [Hive 虚拟列](https://hive.apache.org/docs/latest/language/languagemanual-virtualcolumns/) 给出了对应读点。明确读到的键仍保留。未核实的厂商读文件、写排序和宏开关，以及 ANSI 或 Parquet 字段 ID 等可能改变语义的设置，不套用这条规则。
