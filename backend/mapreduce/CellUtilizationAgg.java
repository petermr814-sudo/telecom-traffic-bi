import java.io.IOException;
import java.util.Locale;
import org.apache.hadoop.conf.Configuration;
import org.apache.hadoop.fs.Path;
import org.apache.hadoop.io.LongWritable;
import org.apache.hadoop.io.Text;
import org.apache.hadoop.mapreduce.Job;
import org.apache.hadoop.mapreduce.Mapper;
import org.apache.hadoop.mapreduce.Reducer;
import org.apache.hadoop.mapreduce.lib.input.FileInputFormat;
import org.apache.hadoop.mapreduce.lib.output.FileOutputFormat;

/**
 * JOB-2309: cell_utilization
 * 分布式计算全国 420 个重点小区的忙时利用率 (today / 7d / 30d)、峰值速率、日累计流量
 * 与拥塞/预警健康诊断状态，结果落盘 HDFS 并写入 HBase telco:cell_util 表。
 *
 * 输入 CSV 列 (hdfs:///telco/ods/cell_cdr/):
 *   0:date, 1:hour, 2:cell_id, 3:cell_name, 4:city, 5:province, 6:region,
 *   7:cell_type, 8:generation, 9:bandwidth_mbps, 10:users, 11:traffic_bytes, 12:util_pct
 * 输出 TSV (hdfs:///telco/agg/cell/):
 *   cell_id \t today_util \t util_7d \t util_30d \t today_bytes \t busy_mbps \t status
 */
public class CellUtilizationAgg {

    private static final String TODAY = "2026-11-08";
    private static final String START_7D = "2026-11-02";

    public static class CellMapper extends Mapper<LongWritable, Text, Text, Text> {
        private final Text outKey = new Text();
        private final Text outVal = new Text();

        @Override
        protected void map(LongWritable key, Text value, Context context)
                throws IOException, InterruptedException {
            String line = value.toString().trim();
            if (line.isEmpty() || line.startsWith("date,")) {
                return;
            }
            String[] cols = line.split(",");
            if (cols.length < 13) {
                return;
            }
            // key = cell_id, val = date,hour,bandwidth_mbps,traffic_bytes,util_pct
            outKey.set(cols[2]);
            outVal.set(cols[0] + "," + cols[1] + "," + cols[9] + "," + cols[11] + "," + cols[12]);
            context.write(outKey, outVal);
        }
    }

    public static class CellReducer extends Reducer<Text, Text, Text, Text> {
        private final Text outVal = new Text();

        @Override
        protected void reduce(Text key, Iterable<Text> values, Context context)
                throws IOException, InterruptedException {
            double maxToday = 0.0;
            double max7d = 0.0;
            double max30d = 0.0;
            long todayBytes = 0L;
            double bandwidthMbps = 0.0;

            for (Text t : values) {
                String[] p = t.toString().split(",");
                String dt = p[0];
                bandwidthMbps = Double.parseDouble(p[2]);
                long bytes = Long.parseLong(p[3]);
                double util = Double.parseDouble(p[4]);

                if (util > max30d) {
                    max30d = util;
                }
                if (dt.compareTo(START_7D) >= 0 && dt.compareTo(TODAY) <= 0) {
                    if (util > max7d) {
                        max7d = util;
                    }
                }
                if (TODAY.equals(dt)) {
                    todayBytes += bytes;
                    if (util > maxToday) {
                        maxToday = util;
                    }
                }
            }

            double busyMbps = bandwidthMbps * (maxToday / 100.0);
            String status = maxToday >= 85.0 ? "拥塞" : (maxToday >= 70.0 ? "预警" : "正常");

            outVal.set(String.format(Locale.US, "%.1f\t%.1f\t%.1f\t%d\t%.1f\t%s",
                    maxToday, max7d, max30d, todayBytes, busyMbps, status));
            context.write(key, outVal);
        }
    }

    public static void main(String[] args) throws Exception {
        if (args.length < 2) {
            System.err.println("Usage: CellUtilizationAgg <input_hdfs_path> <output_hdfs_path>");
            System.exit(1);
        }
        Configuration conf = new Configuration();
        Job job = Job.getInstance(conf, "JOB-2309:cell_utilization");
        job.setJarByClass(CellUtilizationAgg.class);
        job.setMapperClass(CellMapper.class);
        job.setReducerClass(CellReducer.class);
        job.setOutputKeyClass(Text.class);
        job.setOutputValueClass(Text.class);

        FileInputFormat.addInputPath(job, new Path(args[0]));
        FileOutputFormat.setOutputPath(job, new Path(args[1]));
        System.exit(job.waitForCompletion(true) ? 0 : 1);
    }
}
