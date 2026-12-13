import java.io.IOException;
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
 * JOB-2310: province_traffic_rank
 * 按时间窗口 (today / 7d / 30d) 对全国 31 个省级行政区及 7 大区进行流量与 5G 分流聚合，
 * 支撑区域分布 3D 地图、31 省明细排行与 Quick BI 地区分布报表。
 *
 * 输入 CSV 列 (hdfs:///telco/ods/province_cdr/):
 *   0:date, 1:hour, 2:region, 3:province, 4:generation, 5:biz_type, 6:traffic_bytes, 7:users
 * 输出 TSV (hdfs:///telco/agg/province/):
 *   range \t province \t region \t total_bytes \t fiveg_bytes
 */
public class ProvinceTrafficRank {

    private static final String TODAY = "2026-11-08";
    private static final String START_7D = "2026-11-02";

    public static class ProvinceMapper extends Mapper<LongWritable, Text, Text, Text> {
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
            if (cols.length < 8) {
                return;
            }
            String dt = cols[0];
            String region = cols[2];
            String province = cols[3];
            String gen = cols[4];
            long bytes = Long.parseLong(cols[6]);
            long fivegBytes = "5G".equals(gen) ? bytes : 0L;

            outVal.set(bytes + "," + fivegBytes);
            // 30d 窗口包含全部日期
            outKey.set("30d\t" + province + "\t" + region);
            context.write(outKey, outVal);
            // 7d 窗口
            if (dt.compareTo(START_7D) >= 0 && dt.compareTo(TODAY) <= 0) {
                outKey.set("7d\t" + province + "\t" + region);
                context.write(outKey, outVal);
            }
            // today 窗口
            if (TODAY.equals(dt)) {
                outKey.set("today\t" + province + "\t" + region);
                context.write(outKey, outVal);
            }
        }
    }

    public static class ProvinceCombiner extends Reducer<Text, Text, Text, Text> {
        private final Text outVal = new Text();

        @Override
        protected void reduce(Text key, Iterable<Text> values, Context context)
                throws IOException, InterruptedException {
            long sumBytes = 0L;
            long sum5G = 0L;
            for (Text t : values) {
                String[] p = t.toString().split(",");
                sumBytes += Long.parseLong(p[0]);
                sum5G += Long.parseLong(p[1]);
            }
            outVal.set(sumBytes + "," + sum5G);
            context.write(key, outVal);
        }
    }

    public static class ProvinceReducer extends Reducer<Text, Text, Text, Text> {
        private final Text outVal = new Text();

        @Override
        protected void reduce(Text key, Iterable<Text> values, Context context)
                throws IOException, InterruptedException {
            long sumBytes = 0L;
            long sum5G = 0L;
            for (Text t : values) {
                String[] p = t.toString().split(",");
                sumBytes += Long.parseLong(p[0]);
                sum5G += Long.parseLong(p[1]);
            }
            outVal.set(sumBytes + "\t" + sum5G);
            context.write(key, outVal);
        }
    }

    public static void main(String[] args) throws Exception {
        if (args.length < 2) {
            System.err.println("Usage: ProvinceTrafficRank <input_hdfs_path> <output_hdfs_path>");
            System.exit(1);
        }
        Configuration conf = new Configuration();
        Job job = Job.getInstance(conf, "JOB-2310:province_traffic_rank");
        job.setJarByClass(ProvinceTrafficRank.class);
        job.setMapperClass(ProvinceMapper.class);
        job.setCombinerClass(ProvinceCombiner.class);
        job.setReducerClass(ProvinceReducer.class);
        job.setOutputKeyClass(Text.class);
        job.setOutputValueClass(Text.class);

        FileInputFormat.addInputPath(job, new Path(args[0]));
        FileOutputFormat.setOutputPath(job, new Path(args[1]));
        System.exit(job.waitForCompletion(true) ? 0 : 1);
    }
}
